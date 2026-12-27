"""A marked row's settle (docs/design/fast-admission-terminals.md, section 4.2):
Python asks the lease, answers only what the lease decided, and keeps nothing of
its own. The lease here takes the first terminal of a hold, and answers every
later one with it, as the owner does."""

from __future__ import annotations

import asyncio
import base64
import copy
import datetime as dt
import hashlib
import json
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.api_core.exceptions import ServiceUnavailable
from google.cloud.spanner_v1 import param_types
from pydantic import ValidationError

from tests.drain_pass_clock import claim_time_at
from tests.test_fastpath_pilot_route import WORKSPACE, _body, _credit, _request, _seed
from tests.test_fastpath_streams_cohort import _declared_boot, _stream_settings
from trusted_router import catalog, catalog_registry
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.schemas import (
    GatewayHeartbeatRequest,
    GatewayHeartbeatUsage,
    GatewaySettleRequest,
)
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.services import (
    fastpath_heartbeat,
    fastpath_marked,
    fastpath_marks,
    fastpath_settle,
    settle_outbox_apply,
    settle_outbox_drain,
    shape_counts,
)
from trusted_router.services.leased_wire import _instant
from trusted_router.stage_d import (
    FETCH_SNAPSHOT_REASON,
    NOT_STREAMING_SNAPSHOT_REASON,
    billing_pricing_snapshot,
    canonical_pricing_snapshot,
    endpoint_cost_microdollars_from_candidate,
    endpoint_pricing_document,
)
from trusted_router.storage_codec import fits_a_row, json_body
from trusted_router.storage_errors import LeasedAuthorizationSettled, StoreError
from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE
from trusted_router.storage_gcp_request_records import (
    AuthorizationDataError,
    _authorization_from_payload,
    _authorization_payload_json,
    _payload_timestamp,
    gateway_authorization_settled_statement,
    not_admitted_so,
    read_gateway_authorization,
)
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
from trusted_router.storage_models import (
    GatewayAuthorization,
    Generation,
    generation_id_for_authorization,
)
from trusted_router.types import UsageType

DOOR = "10.0.0.1:8080"
LEASE_ID = "AbCdEfGhIjKlMnOpQrSt0_"
USAGE = {"input_tokens": 60, "output_tokens": 20, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
         "price_tier_input_tokens": 0, "reasoning_tokens": 0}


class Lease:
    """One front door, and the lease behind it."""

    def __init__(self) -> None:
        self.winner: dict[str, Any] | None = None
        # What a settle, or a refund, is answered in place of the lease's decision.
        self.instead: dict[str, Any] | None = None
        self.instead_refund: dict[str, Any] | None = None
        # What its first winner's charge is over the one it was sent.
        self.over = 0
        self.down = False
        # What the last row's envelope was sealed with: nothing, if with no
        # admission, and None where it was not admitted here.
        self.sealed: dict[str, Any] | None = None
        # The endpoint that heartbeats named on this open hold, as the owner keeps it.
        self.heartbeat_endpoint: str | None = None
        self.seen: list[tuple[str, dict[str, Any]]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, sent = request.url.path, json.loads(request.content)
        self.seen.append((path, sent))
        if path == "/v1/authorize":
            self.sealed = {
                "Admission": sent["Admission"], "Lease": LEASE_ID, "EndOfLife": "2026-10-14T20:00:00Z",
            } if "Admission" in sent else {}
            return httpx.Response(200, json={
                "Status": "admitted", "Envelope": "sealed-pilot", "EndOfLife": "2026-10-14T20:00:00Z",
                "Lease": LEASE_ID})
        if self.down:
            raise httpx.ConnectError("down", request=request)
        # As FrontDoor.open has it (fastpath/internal/frontdoor/frontdoor.go).
        if (row := sent.get("Row")) is not None and self.sealed is not None:
            own = {"Admission": self.sealed.get("Admission", row["Admission"]), "Unmarked": True}
            if row != (own if "Unmarked" in row else self.sealed):
                return httpx.Response(200, json={"Status": "invalid"})
        if path == "/v1/heartbeat":
            if self.winner is not None:
                return httpx.Response(200, json={"Status": "decided"})
            endpoint = sent.get("Endpoint")
            if self.heartbeat_endpoint is None and endpoint:
                self.heartbeat_endpoint = endpoint
            elif self.heartbeat_endpoint is not None and endpoint and endpoint != self.heartbeat_endpoint:
                return httpx.Response(200, json={
                    "Status": "rejected", "Hold": {"Before": 1, "Rule": "endpoint_mismatch"},
                })
            return httpx.Response(200, json={
                "Status": "accepted", "Deadline": "2026-10-14T18:00:00Z",
                "Hold": {"Before": 0, "Counts": sent["Counts"], "Endpoint": endpoint} if sent.get("Tell") else None,
            })
        instead = self.instead if path == "/v1/settle" else self.instead_refund
        if instead is not None:
            return httpx.Response(200, json=instead)
        if self.winner is None:
            if (
                path == "/v1/settle"
                and (endpoint := sent.get("Endpoint"))
                and self.heartbeat_endpoint is not None
                and self.heartbeat_endpoint != endpoint
            ):
                return httpx.Response(200, json={"Status": "endpoint_mismatch"})
            self.winner = {"Status": "won", "Kind": "refund", "Charge": 0} if path == "/v1/refund" else {
                "Status": "won", "Kind": "settle", "Charge": sent["Charge"] + self.over, "Digest": base64.b64encode(
                    hashlib.sha256(base64.b64decode(sent["Full"])).digest()).decode()}
        return httpx.Response(200, json=self.winner)

    def settles(self) -> list[dict[str, Any]]:
        return [sent for path, sent in self.seen if path == "/v1/settle"]


@pytest.fixture
def lease(monkeypatch: pytest.MonkeyPatch) -> Lease:
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)
    monkeypatch.setattr(fastpath_marks, "held_back", lambda *_args: False)
    lease = Lease()
    monkeypatch.setattr(gateway, "_fastpath_client", fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0,
        transport=httpx.MockTransport(lease.handle), names_every_row=True))
    return lease


def settings(**changes: Any) -> Settings:
    return _stream_settings(**{
        "fastpath_full_record": True, "fastpath_marked_settles": True, "fastpath_settle_followups": True,
        "fastpath_settle_mark_workspaces": WORKSPACE, **changes})


class Marked:
    """A marked stream, and what its store holds of it."""

    def __init__(
        self, mark: str | None = "settle", *, marks: bool | None = None, ceiling: bool = False, **body: Any,
    ) -> None:
        """`marks` is whether its workspace has marks: by `mark`, unless it is told.
        `ceiling` is whether its lease can hold less than its estimate."""
        self.store, self.database, self.key = _seed()
        _declared_boot(self.store, declares=True)
        self.database.fastpath_leases[LEASE_ID] = {
            "workspace_id": WORKSPACE, "state": "open", "retire_at": None, "admit_floor": None}
        mark_settings: dict[str, Any] = {}
        if not (mark if marks is None else marks):
            mark_settings["fastpath_settle_mark_workspaces"] = ""
        if mark == fastpath_marks.SETTLES_AND_HEARTBEATS:
            mark_settings.update(
                fastpath_heartbeat_fields=True,
                fastpath_heartbeat_rules=True,
                fastpath_marked_heartbeats=True,
                fastpath_heartbeat_mark_workspaces=WORKSPACE,
            )
        self.authorized = gateway._authorize_gateway_sync(
            _request(), _body(self.key.hash, **{"stream": True, **body}),
            settings(fastpath_stream_ceiling=ceiling, **mark_settings))["data"]
        self.id = self.authorized["authorization_id"]
        self.before = self.held()
        assert self.row().lease_mark == mark and not self.row().settled

    def row(self) -> GatewayAuthorization:
        row = self.store.get_gateway_authorization(self.id)
        assert row is not None
        return row

    def body(self, **changes: Any) -> GatewaySettleRequest:
        return GatewaySettleRequest(**{
            "authorization_id": self.id, "actual_input_tokens": 90, "actual_output_tokens": 40,
            "request_id": "req-marked", "finish_reason": "stop", "status": "success", "streamed": True,
            "elapsed_seconds": 1.0, "route_type": "chat.completions",
            "selected_endpoint": self.authorized["endpoint_id"], **changes})

    def settle(self, **changes: Any) -> dict[str, Any]:
        return gateway._settle_gateway_authorization(self.body(**changes), success=True, settings=settings())["data"]

    def held(self) -> str:
        """Everything a settle's records would change, spelled out."""
        return json.dumps([
            self.database.gateway_authorizations, self.database.reservations, list(self.database.settle_outbox.values()),
            self.database.generation_records, _credit(self.database),
            {str(key): row for key, row in self.database.typed[KEY_LIMIT_TABLE].items()},
            self.database.operational_analytics_outbox, self.database.analytics_outbox,
        ], default=str, sort_keys=True)

    def written(self) -> bool:
        return self.held() != self.before

    def write_winner(self, sent: dict[str, Any]) -> None:
        write_winner(self.database, self.id, sent)


def write_winner(database: Any, authorization_id: str, sent: dict[str, Any]) -> None:
    """What the auditor does with the winner's record, as far as a retry or a read
    sees: the row gets the record's facts, and the generation is written at the
    row's time (fastpath/internal/auditor/settlerows.go)."""
    record = json.loads(base64.b64decode(sent["Full"]))
    row, generation = database.gateway_authorizations[authorization_id], record["generation"]
    _end(database, _authorization_from_payload(row["payload"]), record["authorization"])
    database.generation_records[generation["generation_id"]] = {
        **generation, "payload": json.dumps({
            **json.loads(generation["payload"]), "created_at": _payload_timestamp(row["created_at"])})}


def beaten(row: dict[str, Any], endpoint: str, counts: dict[str, int] = USAGE) -> None:
    """What a stream's third heartbeat leaves in its row, which is nothing but columns."""
    row.update(heartbeat_seq=3, heartbeat_at=row["created_at"], heartbeat_hash="h", started_at=row["created_at"],
               selected_endpoint_id=endpoint, delivered_usage=json.dumps(counts, sort_keys=True, separators=(",", ":")))


def write_refund(database: Any, authorization_id: str) -> None:
    """The row as the write of a refund leaves it."""
    authorization = _authorization_from_payload(database.gateway_authorizations[authorization_id]["payload"])
    authorization.record_finalization(
        success=False, actual_microdollars=0, selected_usage_type=UsageType.CREDITS, generation=None)
    _end(database, authorization, {})


def _end(database: Any, authorization: GatewayAuthorization, record: dict[str, Any]) -> None:
    """The one write that ends a row, whose payload gets its heartbeats' columns."""
    sql, params, types = gateway_authorization_settled_statement(param_types, authorization)
    params.update((name, record[name]) for name in params if name in record)
    assert database.run_in_transaction(
        lambda transaction: transaction.execute_update(sql, params=params, param_types=types)) == 1


def _refused(marked: Marked, **changes: Any) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        marked.settle(**changes)
    return caught.value


def test_a_settle_that_won_is_finished_and_leaves_its_records_to_the_auditor(lease: Lease) -> None:
    marked = Marked()
    data = marked.settle()
    (sent,) = lease.settles()
    assert data == {
        "authorization_id": marked.id, "settled": True, "disposition": "finalized",
        "finalization_outcome": "settled", "generation_id": data["generation_id"],
        "cost": sent["Charge"] / 1_000_000, "cost_microdollars": sent["Charge"], "usage_type": "Credits",
        "limit_usage_type": "Credits", "model": marked.authorized["model"], "provider": marked.authorized["provider"],
        "endpoint_id": marked.authorized["endpoint_id"], "region": marked.row().region,
        "input_tokens": 90, "output_tokens": 40, "reasoning_tokens": 0, "cache_read_input_tokens": 0,
    }
    assert sent["Charge"] > 0 and sent["Origin"] == "older"
    record = json.loads(base64.b64decode(sent["Full"]))
    assert record["v"] == 1 and record["generation"]["generation_id"] == data["generation_id"]
    assert not marked.written()


def test_an_authorize_that_asks_for_more_than_a_column_holds_is_not_marked(lease: Lease) -> None:
    """No read would take its row with the mark, and as any other it is settled."""
    unmarked = Marked(mark=None, marks=True, ceiling=True, max_output_tokens=2**63)
    assert unmarked.row().stage_d_max_output_tokens == 2**63 and lease.sealed
    assert unmarked.settle()["settled"] is True and unmarked.row().settled
    assert Marked(ceiling=True, max_output_tokens=2**20).row().stage_d_max_output_tokens == 2**20


def test_a_retry_after_a_lost_reply_sends_the_same_bytes_and_is_finished(lease: Lease) -> None:
    marked = Marked()
    first = marked.settle()
    assert marked.settle() == first
    one, two = lease.settles()
    assert one == two and not marked.written()


def test_marked_settle_lost_reply_other_body_waits_for_winner_record(lease: Lease) -> None:
    """Body A won and its reply was lost. Body B is told to try again until A's
    record is on the row, and then has A's facts and never its own."""
    marked = Marked()
    won = marked.settle()
    for _ in range(2):
        refused = _refused(marked, actual_output_tokens=41)
        assert refused.status_code == 503 and refused.headers == {"Retry-After": "1"}
        assert not marked.written()
    marked.write_winner(lease.settles()[0])
    asked = len(lease.settles())
    data = marked.settle(actual_output_tokens=41)
    assert data["already_settled"] is True and data["finalization_outcome"] == "settled"
    assert (data["output_tokens"], data["cost_microdollars"]) == (40, won["cost_microdollars"])
    assert data["generation_id"] == won["generation_id"]
    # The row answers, and the lease is asked no more.
    assert len(lease.settles()) == asked


def test_decided_retry_other_body_older_wire_plain_final(lease: Lease) -> None:
    """The gateway takes a plain shape with its cost as final, a zero one too, and
    would file a 409 as dead: whatever the lease decided, the other body is told it
    in that shape."""
    marked = Marked()
    lease.instead = {"Status": "won", "Kind": "refund", "Charge": 0}
    first = marked.settle()
    other = marked.settle(actual_output_tokens=41)
    assert other == first and (other["already_settled"], other["cost_microdollars"]) == (True, 0)


def test_a_win_that_does_not_tell_its_record_waits_for_the_row(lease: Lease) -> None:
    """A node older than the digest, or one that was not told it: whose body won
    is not known, so neither are its facts."""
    marked = Marked()
    lease.instead = {"Status": "won", "Kind": "settle", "Charge": 300}
    assert _refused(marked).status_code == 503 and not marked.written()


def _reason(caplog: pytest.LogCaptureFixture) -> str:
    (line,) = [each.getMessage() for each in caplog.records if "async_settle.unavailable" in each.getMessage()]
    return line.partition("reason=")[2]


@pytest.mark.parametrize(("answer", "reason"), [
    ({"Status": "recorded"}, "lease_recorded"),
    ({"Status": "failed"}, "lease_undecided"),
    ({"Status": "settled", "Outcome": "pending"}, "lease_undecided"),
    ({"Status": "won", "Charge": 300}, "lease_undecided"),
    (None, "lease_undecided"),
], ids=["drain_log", "failed", "closed_lease_with_no_outcome", "a_winner_of_no_kind", "no_answer"])
def test_until_the_lease_decides_the_answer_is_a_retry_and_nothing_is_kept(
    lease: Lease, caplog: pytest.LogCaptureFixture, answer: dict[str, Any] | None, reason: str,
) -> None:
    """Only a settle that the lease has durably gives the reason that the alert on
    a surge of these leaves out."""
    marked = Marked()
    lease.instead, lease.down = answer, answer is None
    refused = _refused(marked)
    assert refused.status_code == 503 and refused.headers == {"Retry-After": "1"}
    assert not marked.written() and _reason(caplog) == reason
    assert any("fastpath marked settle undecided" in record.getMessage() for record in caplog.records)
    # The lease decides later, and the retry is told so.
    lease.instead, lease.down = None, False
    assert marked.settle()["disposition"] == "finalized" and not marked.written()


def test_its_own_record_at_another_charge_is_a_retry(lease: Lease, caplog: pytest.LogCaptureFixture) -> None:
    """No owner answers so. The auditor would refuse to write that record, so the
    customer is not told a charge that nothing will have."""
    marked = Marked()
    lease.over = 1
    assert _refused(marked).status_code == 503 and not marked.written()
    (told,) = [each for each in caplog.records if each.levelno == logging.ERROR]
    assert "won at another charge" in told.getMessage()


def test_an_unmarked_settle_is_booked_at_the_charge_that_won(lease: Lease) -> None:
    """As before marks: Python writes its rows, and at the lease's charge."""
    unmarked = Marked(mark=None)
    lease.over = 1
    data = unmarked.settle()
    (sent,) = lease.settles()
    assert data["disposition"] == "already_finalized" and data["cost_microdollars"] == sent["Charge"] + 1
    assert unmarked.row().finalized_cost_microdollars == sent["Charge"] + 1


@pytest.mark.parametrize("answer", [
    {"Status": "won", "Kind": "refund", "Charge": 0},
    {"Status": "won", "Kind": "release", "Charge": 0},
    {"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True},
    {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True},
], ids=["refund_won", "release_won", "closed_refunded", "closed_released"])
def test_a_hold_that_ended_uncharged_has_a_refunds_records(lease: Lease, answer: dict[str, Any]) -> None:
    marked = Marked()
    lease.instead = answer
    data = marked.settle()
    assert data == {
        "authorization_id": marked.id, "settled": False, "already_settled": True, "disposition": "already_finalized",
        "finalization_outcome": "refunded", "cost": 0.0, "cost_microdollars": 0,
    }
    row = marked.row()
    assert row.settled and row.finalization_outcome == "refunded" and row.finalized_generation_id is None
    assert not marked.database.generation_records and not marked.database.settle_outbox
    # With no intent to resolve, the same commit starts the row's retention.
    assert marked.database.gateway_authorizations[marked.id]["terminal_at"] is not None
    # A retry is answered from the row.
    asked = len(lease.settles())
    assert marked.settle() == data and len(lease.settles()) == asked


def test_a_hold_reaped_at_a_heartbeat_has_the_reaps_records(lease: Lease) -> None:
    marked = Marked()
    beaten(marked.database.gateway_authorizations[marked.id], marked.authorized["endpoint_id"])
    lease.instead = {
        "Status": "won", "Kind": "reap", "Charge": 77, "SnapshotSeq": 3,
        "Snapshot": {"counts": USAGE, "endpoint": marked.authorized["endpoint_id"], "charge": 77}}
    data = marked.settle()
    assert (data["disposition"], data["finalization_outcome"]) == ("reaped_snapshot", "reaped_snapshot")
    assert (data["cost_microdollars"], data["output_tokens"]) == (77, 20)
    assert len(marked.database.generation_records) == 1 and not marked.database.settle_outbox


def test_a_reap_at_an_endpoint_that_its_row_did_not_let_in_writes_nothing(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """No read would take the row that it left. Every one that can end a row so."""
    def reaped(endpoint: str, **answer: Any) -> dict[str, Any]:
        return {**answer, "SnapshotSeq": 3, "Snapshot": {"counts": USAGE, "endpoint": endpoint, "charge": 77}}

    won = {"Status": "won", "Kind": "reap", "Charge": 77}
    disposed = {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 77, "CostKnown": True}
    now = dt.datetime(2100, 1, 1, tzinfo=dt.UTC)
    for answer in (won, disposed):
        marked = Marked()
        lease.instead = lease.instead_refund = reaped("b/y@openai/prepaid", **answer)
        assert _refused(marked).status_code == 503 and not marked.written()
        assert _refund(marked)["disposition"] == "intent_durable" and _drain(marked) == "pending"
        assert not marked.row().settled
        caplog.clear()
        lease.winner, lease.instead, lease.instead_refund = reaped("b/y@openai/prepaid", **disposed), None, None
        assert fastpath_settle.reconcile_reaped(
            gateway._fastpath_client, marked.store, marked.id, now=now, grace_seconds=1) == fastpath_settle.RECONCILED_PENDING
        assert fastpath_marked.as_decided(gateway._fastpath_client, marked.row()).settled is False
        told = [each.getMessage() for each in caplog.records if "did not let in" in each.getMessage()]
        assert told == [f"fastpath leased reap at an endpoint its row did not let in authorization_id={marked.id} snapshot_seq=3"] * 2
        assert not marked.row().settled and not marked.database.generation_records
        # An unmarked row's is as it was.
        unmarked = Marked(mark=None)
        lease.instead = reaped("b/y@openai/prepaid", **answer)
        assert unmarked.settle()["disposition"] == "reaped_snapshot" and unmarked.row().settled


def test_a_reap_of_counts_that_no_row_holds_writes_nothing(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Each count fits and the prompt that they make does not, which no read would
    take the row with. No heartbeat of such is sent to an owner."""
    endpoint = "anthropic/claude-opus-4.8@anthropic/prepaid"
    snapshot = {"counts": {**USAGE, "input_tokens": 1, "output_tokens": 0, "cache_read_input_tokens": 2**63 - 1},
                "endpoint": endpoint, "charge": 77}
    won = {"Status": "won", "Kind": "reap", "Charge": 77, "SnapshotSeq": 3, "Snapshot": snapshot}
    disposed = {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 77, "CostKnown": True, "SnapshotSeq": 3,
                "Snapshot": snapshot}
    for answer in (won, disposed):
        marked = Marked(model="anthropic/claude-opus-4.8")
        assert marked.authorized["endpoint_id"] == endpoint
        lease.instead = lease.instead_refund = answer
        assert _refused(marked).status_code == 503 and not marked.written()
        assert _refund(marked)["disposition"] == "intent_durable" and _drain(marked) == "pending"
        caplog.clear()
        lease.winner, lease.instead, lease.instead_refund = disposed, None, None
        assert fastpath_settle.reconcile_reaped(
            gateway._fastpath_client, marked.store, marked.id, now=dt.datetime(2100, 1, 1, tzinfo=dt.UTC), grace_seconds=1,
        ) == fastpath_settle.RECONCILED_PENDING
        told = [each.getMessage() for each in caplog.records if "no row holds" in each.getMessage()]
        assert told == [f"fastpath leased reap of counts that no row holds authorization_id={marked.id} snapshot_seq=3"]
        assert not marked.row().settled and not marked.database.generation_records
    # One that fits is the row's end.
    snapshot["counts"]["cache_read_input_tokens"] -= 1
    data = marked.settle()
    assert data["finalization_outcome"] == "reaped_snapshot" and data["input_tokens"] == 2**63 - 1
    assert marked.row().settled


def test_a_zero_reap_has_its_records_and_the_settles_at_no_cost(lease: Lease) -> None:
    marked = Marked()
    lease.instead = {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0}
    data = marked.settle()
    assert data["finalization_outcome"] == "refunded" and data["cost_microdollars"] == 0
    row = marked.row()
    assert row.zero_reap_at is not None and row.finalized_generation_id is not None
    (generation,) = marked.database.generation_records.values()
    assert json.loads(generation["payload"])["total_cost_microdollars"] == 0
    assert not marked.database.settle_outbox
    assert marked.settle() == data


def test_a_retry_after_its_endpoint_left_the_catalog_costs_and_says_the_same(
    lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    marked = Marked()
    endpoint_id, model_id = marked.authorized["endpoint_id"], marked.authorized["model"]
    first = marked.settle()
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, endpoint_id)
    monkeypatch.delitem(catalog.MODELS, model_id)
    assert gateway._endpoint_for_id_compat(endpoint_id) is None and gateway.MODELS.get(model_id) is None
    assert marked.settle() == first
    one, two = lease.settles()
    assert one == two
    # It names no endpoint: the row's own, whatever else serves the model now.
    assert marked.settle(selected_endpoint=None) == first
    assert marked.settle(selected_endpoint=None, selected_model=model_id) == first


def test_a_settle_by_a_provider_this_process_does_not_list_is_named_by_its_id(
    lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    marked = Marked()
    provider = marked.authorized["provider"]
    for each in (gateway, settle_outbox_apply):
        monkeypatch.setattr(each, "PROVIDERS", {name: one for name, one in each.PROVIDERS.items() if name != provider})
    assert marked.settle()["provider"] == provider
    (sent,) = lease.settles()
    generation = json.loads(json.loads(base64.b64decode(sent["Full"]))["generation"]["payload"])
    assert (generation["provider"], generation["provider_name"]) == (provider, provider)


def test_a_settle_whose_inputs_cannot_be_frozen_is_a_retry(lease: Lease, monkeypatch: pytest.MonkeyPatch) -> None:
    marked = Marked()

    def broken(_body: Any) -> Any:
        raise ValueError("no inputs")

    monkeypatch.setattr(gateway, "_settle_repair_metadata", broken)
    assert _refused(marked).status_code == 503 and not lease.settles() and not marked.written()


def test_a_settle_whose_record_cannot_be_made_is_a_retry(lease: Lease, monkeypatch: pytest.MonkeyPatch) -> None:
    marked = Marked()
    monkeypatch.setattr(fastpath_settle, "full_record_v1", _raises(ValueError("no record")))
    assert _refused(marked).status_code == 503 and not lease.settles() and not marked.written()


def test_a_settle_whose_record_is_too_large_is_not_sent_short(lease: Lease, monkeypatch: pytest.MonkeyPatch) -> None:
    """The short one that an unmarked settle sends would win with nothing for the
    auditor to write the rows from."""
    marked = Marked()
    refused = _refused(marked, finish_reason="x" * fastpath_settle.FULL_RECORD_MAX_BYTES)
    assert refused.status_code == 503 and not lease.settles() and not marked.written()
    assert marked.settle()["disposition"] == "finalized"
    size = len(base64.b64decode(lease.settles()[0]["Full"]))
    monkeypatch.setattr(fastpath_settle, "FULL_RECORD_MAX_BYTES", size)
    assert marked.settle()["disposition"] == "finalized" and len(lease.settles()) == 2
    monkeypatch.setattr(fastpath_settle, "FULL_RECORD_MAX_BYTES", size - 1)
    assert _refused(marked).status_code == 503 and len(lease.settles()) == 2


# -- the records of a hold that ended otherwise, when the store does not take them --

REFUNDED = {"Status": "won", "Kind": "refund", "Charge": 0}
REAPED_AT_NOTHING = {
    "Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0}


def _raises(exc: Exception) -> Any:
    def raising(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return raising


@pytest.mark.parametrize(("answer", "method", "exc"), [
    (REFUNDED, "typed_finalize_leased_result", ServiceUnavailable("down")),
    (REAPED_AT_NOTHING, "typed_record_zero_reap_settle", ServiceUnavailable("down")),
    (REAPED_AT_NOTHING, "typed_record_zero_reap_settle", StoreError("an intent has them to write")),
], ids=["the_decision", "the_zero_cost_records", "an_intent_in_the_way"])
def test_records_that_the_store_does_not_take_are_a_retry(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], method: str, exc: Exception,
) -> None:
    marked = Marked()
    lease.instead = answer
    with monkeypatch.context() as down:
        down.setattr(type(marked.store), method, _raises(exc))
        assert _refused(marked).status_code == 503
    assert marked.settle()["finalization_outcome"] == "refunded"


def test_a_row_that_cannot_be_read_back_is_a_retry(lease: Lease, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lease tells of another body's win, and the row does not answer."""
    marked = Marked()
    lease.instead = {"Status": "won", "Kind": "settle", "Charge": 300}
    read, reads = type(marked.store).get_gateway_authorization, 0

    def once(store: Any, authorization_id: str) -> Any:
        nonlocal reads
        reads += 1
        if reads > 1:
            raise ServiceUnavailable("down")
        return read(store, authorization_id)

    monkeypatch.setattr(type(marked.store), "get_gateway_authorization", once)
    assert _refused(marked).status_code == 503 and reads == 2


def test_a_hold_that_another_process_records_first_is_told_by_its_row(
    lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    marked = Marked()
    lease.instead = REFUNDED
    finalize = type(marked.store).typed_finalize_leased_result

    def second(store: Any, *args: Any, **kwargs: Any) -> Any:
        finalize(store, *args, **kwargs)
        raise LeasedAuthorizationSettled(marked.row())

    monkeypatch.setattr(type(marked.store), "typed_finalize_leased_result", second)
    data = marked.settle()
    assert (data["already_settled"], data["finalization_outcome"]) == (True, "refunded")


def test_a_zero_reaps_records_are_asked_for_once(lease: Lease, monkeypatch: pytest.MonkeyPatch) -> None:
    marked = Marked()
    lease.instead = REAPED_AT_NOTHING
    record, calls = type(marked.store).typed_record_zero_reap_settle, 0

    def counted(store: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return record(store, *args, **kwargs)

    monkeypatch.setattr(type(marked.store), "typed_record_zero_reap_settle", counted)
    assert marked.settle() == marked.settle() and calls == 1


def test_a_zero_reap_that_another_settle_records_first_is_told_by_its_row(
    lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store tells only that it wrote nothing, so the row is read again."""
    marked = Marked()
    lease.instead = REAPED_AT_NOTHING
    record, first = type(marked.store).typed_record_zero_reap_settle, True

    def second(store: Any, *args: Any, **kwargs: Any) -> Any:
        if first:
            assert record(store, *args, **kwargs) is not None
        return None

    monkeypatch.setattr(type(marked.store), "typed_record_zero_reap_settle", second)
    data, asked = marked.settle(), len(lease.settles())
    assert marked.row().finalized_generation_id is not None
    assert marked.settle() == data and len(lease.settles()) == asked
    # Nobody wrote it, whatever the reason.
    first, marked = False, Marked()
    lease.instead = REAPED_AT_NOTHING
    assert _refused(marked).status_code == 503 and not marked.database.generation_records


def test_the_front_door_is_told_the_row_that_an_envelope_is_on(lease: Lease) -> None:
    """It alone can open one, and acts on none that is another request's. One from
    before marks takes nothing that it does not know, so where no settle can be
    marked it is told nothing of a row with no mark."""
    client = gateway._fastpath_client
    assert client is not None
    for mark, named in (("settle", True), (None, True), (None, False), ("settle", False)):
        client.names_every_row = named
        for terminal in (Marked.settle, _refund):
            lease.winner, lease.seen = None, []
            marked = Marked(mark=mark)
            terminal(marked)
            (admitted, asked) = [sent for _path, sent in lease.seen]
            assert ("Admission" in admitted, "Row" in asked) == (mark is not None, mark is not None or named)
            row = marked.row()
            admission = fastpath_marks.admission(
                authorization_id=marked.id, reservation_id=str(row.credit_reservation_id), workspace_id=WORKSPACE,
                key_hash=marked.key.hash, idempotency_key=str(row.idempotency_key),
                fingerprint=str(row.idempotency_fingerprint), estimate=row.estimated_microdollars)
            if mark:
                assert asked["Row"] == lease.sealed and admitted["Admission"] == admission
            elif named:
                assert asked["Row"] == {"Admission": admission, "Unmarked": True}
            (reservation,) = marked.database.reservations.values()
            assert reservation["reservation_id"] == row.credit_reservation_id


@pytest.mark.parametrize("body", [
    {"stream": False}, {"stream": False, "route_type": "responses"}, {"stream": True},
    {"stream": True, "route_type": "responses"},
], ids=["chat", "responses", "a chat stream held back", "a responses stream held back"])
def test_an_unmarked_row_of_a_workspace_with_marks_is_its_envelopes_own(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any],
) -> None:
    """Its envelope has its admission as a marked one's does, so it is held to it:
    by what the row reads back as, to the digest its lease was asked with."""
    monkeypatch.setattr(fastpath_marks, "held_back", lambda *_args: True)
    marked = Marked(mark=None, marks=True, **body)
    assert lease.sealed
    assert marked.settle(streamed=body["stream"])["settled"] is True
    (_path, sent) = lease.seen[-1]
    assert sent["Row"] == {"Admission": lease.sealed["Admission"], "Unmarked": True} and lease.winner is not None
    # The hundredth is a stream that its id alone kept unmarked, and its settle says so
    # in the totals that a size's gate reads. Another's does not.
    counted = shape_counts.LEASED.pending()
    hour = dt.datetime.fromisoformat(marked.row().created_at).astimezone(dt.UTC)
    assert shape_counts.HELD_BACK.totals() == ({f"step=8 admitted={hour:%Y-%m-%dT%H}": 1} if body["stream"] else {})
    assert sum(count for name, count in counted.items() if name.startswith("settle wire=")) == 1


def test_an_unmarked_row_with_a_marked_ones_envelope_is_never_settled_or_refunded(
    lease: Lease, caplog: pytest.LogCaptureFixture,
) -> None:
    """Its settle would charge the other's hold, and the other be answered by it."""
    Marked()
    another = lease.sealed
    for marks in (False, True):
        for terminal in (Marked.settle, _refund):
            with pytest.MonkeyPatch.context() as held_back:
                held_back.setattr(fastpath_marks, "held_back", lambda *_args: True)
                unmarked = Marked(mark=None, marks=marks)
            lease.sealed = another
            caplog.clear()
            data = terminal(unmarked)
            assert data["disposition"] == "intent_durable" and not unmarked.row().settled
            # And it is not told of as a marked row's, which it is not: an unmarked row's
            # terminal that the lease calls invalid stays as it was before marks.
            assert not [each for each in caplog.records if "marked row's envelope" in each.getMessage()]
            assert _drain(unmarked) == "pending" and lease.winner is None
            assert not _beat(unmarked).accepted
            assert not unmarked.database.generation_records


def _beat(marked: Marked) -> fastpath_heartbeat.Forwarded:
    return fastpath_heartbeat.forward(
        gateway._fastpath_client, marked.row(), seq=1, digest=b"h" * 32, counts=USAGE, running=100,
        selected_endpoint_id=marked.authorized["endpoint_id"])


def test_a_heartbeat_says_what_row_its_envelope_is_on(lease: Lease, caplog: pytest.LogCaptureFixture) -> None:
    """It charges the hold that the envelope names, as a terminal does."""
    unmarked = Marked(mark=None)
    assert _beat(unmarked).accepted and lease.seen[-1][1]["Row"]["Unmarked"] is True
    Marked()
    another = lease.sealed
    marked = Marked()
    assert _beat(marked).accepted and lease.seen[-1] == ("/v1/heartbeat", {**lease.seen[-1][1], "Row": lease.sealed})
    assert not [each for each in caplog.records if each.levelno == logging.ERROR]
    lease.sealed = another
    assert _beat(marked) == fastpath_heartbeat.Forwarded(reason="out_of_cohort")
    (told,) = [each.getMessage() for each in caplog.records if each.levelno == logging.ERROR]
    assert told == f"fastpath.heartbeat_divergence authorization_id={marked.id} seq=1 status=invalid"


@pytest.mark.parametrize("damage", [
    lambda row: _both("estimated_microdollars", 1)(row), lambda row: _payload(idempotency_key="another")(row),
    lambda row: _both("idempotency_fingerprint", "0f" * 32)(row),
    lambda row: (row.update(reservation_id="another"), _payload(credit_reservation_id="another")(row)),
], ids=["its estimate", "its key", "its fingerprint", "its reservation"])
def test_a_row_that_is_not_as_it_was_admitted_is_never_settled_or_refunded(lease: Lease, damage: Any) -> None:
    """In every place that says it, so that only the envelope on it tells."""
    marked = Marked()
    damage(marked.database.gateway_authorizations[marked.id])
    marked.before = marked.held()
    assert marked.row().lease_mark == "settle"
    assert _refused(marked).status_code == 503 and not marked.written()
    assert _refund(marked)["disposition"] == "intent_durable" and _drain(marked) == "pending"
    assert lease.winner is None and not marked.row().settled


def test_a_row_with_the_envelope_of_another_of_its_lease_is_never_settled(lease: Lease) -> None:
    """Both end at one time, and the lease would charge the other."""
    Marked()
    another = lease.sealed
    marked = Marked()
    assert lease.sealed != another
    lease.sealed = another
    assert _refused(marked).status_code == 503 and lease.winner is None and not marked.written()


def test_an_envelope_that_is_not_its_rows_is_told_of_and_tried_again(
    lease: Lease, caplog: pytest.LogCaptureFixture,
) -> None:
    marked = Marked()
    lease.instead = lease.instead_refund = {"Status": "invalid"}
    assert _refused(marked).status_code == 503 and not marked.written()
    assert _refund(marked)["disposition"] == "intent_durable"
    told = [each.getMessage() for each in caplog.records if each.levelno == logging.ERROR]
    assert told == [f"fastpath marked row's envelope is not its own authorization_id={marked.id}"] * 2


def test_no_lease_is_asked_of_a_settle_at_what_its_row_did_not_let_in(
    lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every wire names an endpoint of the row's, and this holds whoever asks."""
    marked, ask = Marked(), fastpath_marked.settle

    def another(*args: Any, **kwargs: Any) -> Any:
        *given, intent = args
        return ask(*given, replace(intent, selected_endpoint_id="b/y@openai/prepaid"), **kwargs)

    monkeypatch.setattr(fastpath_marked, "settle", another)
    assert _refused(marked).status_code == 503 and not lease.settles()
    _reaped(marked)
    assert _refused(marked).status_code == 503 and not marked.database.generation_records


def test_a_marked_settle_names_only_what_its_row_authorized(lease: Lease) -> None:
    marked = Marked()
    other = next(endpoint for endpoint in catalog.MODEL_ENDPOINTS.values()
                 if endpoint.id.endswith("/prepaid") and endpoint.model_id != marked.authorized["model"])
    for changes in ({"selected_endpoint": other.id}, {"selected_endpoint": None, "selected_model": other.model_id}):
        assert _refused(marked, **changes).status_code == 400
    assert not lease.settles() and not marked.written()


def test_the_endpoint_is_the_first_of_the_row_that_serves_the_model() -> None:
    row = GatewayAuthorization(
        id="gwa-1", workspace_id=WORKSPACE, key_hash="k", model_id="a/x", provider="p", usage_type=UsageType.CREDITS,
        estimated_microdollars=5, endpoint_id="a/x@p/prepaid",
        candidate_endpoint_ids=["a/x@p/prepaid", "b/y-mini@q/prepaid", "b/y@q/prepaid", "b/y@p/prepaid"],
        candidate_model_ids=["a/x", "b/y-mini", "b/y", "b/y"])

    def chosen(**named: Any) -> str | None:
        return gateway._marked_endpoint_id(row, GatewaySettleRequest(authorization_id="gwa-1", **named))

    assert chosen() == "a/x@p/prepaid"
    assert chosen(selected_model="b/y") == "b/y@q/prepaid"
    assert chosen(selected_model="b/y", selected_endpoint="b/y@p/prepaid") == "b/y@p/prepaid"
    assert chosen(selected_model="c/z") is None and chosen(selected_endpoint="c/z@p/prepaid") is None
    # No catalog has any of them: what is made of one is its id, unless a heartbeat
    # names another.
    for alone, recorded, made in (
            (True, None, True), (True, "a/x@p/prepaid", True), (True, "b/y@q/prepaid", False),
            (False, None, True), (False, "a/x@p/prepaid", True), (False, "b/y@q/prepaid", False)):
        row.candidate_endpoint_ids = ["a/x@p/prepaid", *([] if alone else ["b/y@q/prepaid"])]
        row.candidate_model_ids = ["a/x", *([] if alone else ["b/y"])]
        row.selected_endpoint_id = recorded
        endpoint = gateway._marked_settlement_endpoint(row, "a/x@p/prepaid")
        assert (endpoint is not None) is made
        if endpoint is not None:
            assert (endpoint.id, endpoint.model_id, endpoint.provider, endpoint.usage_type) == (
                "a/x@p/prepaid", "a/x", "p", "Credits")


def _no_candidates(row: GatewayAuthorization) -> None:
    row.candidate_endpoint_ids, row.candidate_model_ids = [], []


def _no_models(row: GatewayAuthorization) -> None:
    row.candidate_model_ids = []


def _a_model_too_few(row: GatewayAuthorization) -> None:
    row.candidate_endpoint_ids = [*row.candidate_endpoint_ids, "b/y@q/prepaid"]


def _one_before_it(row: GatewayAuthorization) -> None:
    row.candidate_endpoint_ids = ["b/y@q/prepaid", *row.candidate_endpoint_ids]
    row.candidate_model_ids = ["b/y", *row.candidate_model_ids]


def _another_model_beside_it(row: GatewayAuthorization) -> None:
    row.candidate_model_ids = ["b/y", *row.candidate_model_ids[1:]]


def _prices_for_one_more(row: GatewayAuthorization) -> None:
    """As of a row that lost its second candidate from both its lists."""
    prices = json.loads(row.pricing_snapshot or "")
    prices["candidates"].append({**prices["candidates"][0], "endpoint_id": "b/y@q/prepaid"})
    row.pricing_snapshot = canonical_pricing_snapshot(prices)


def _prices_in_another_order(row: GatewayAuthorization) -> None:
    _prices_for_one_more(row)
    prices = json.loads(row.pricing_snapshot or "")
    row.pricing_snapshot = canonical_pricing_snapshot({**prices, "candidates": prices["candidates"][::-1]})
    row.candidate_endpoint_ids = [*row.candidate_endpoint_ids, "b/y@q/prepaid"]
    row.candidate_model_ids = [*row.candidate_model_ids, "b/y"]


def _prices_in_other_words(row: GatewayAuthorization) -> None:
    row.pricing_snapshot = json.dumps(json.loads(row.pricing_snapshot or ""), sort_keys=True)


def _one_more(endpoint: str, model: str) -> Any:
    """Another endpoint, with its prices beside it."""
    def broken(row: GatewayAuthorization) -> None:
        prices = json.loads(row.pricing_snapshot or "")
        prices["candidates"].append({**prices["candidates"][0], "endpoint_id": endpoint})
        row.pricing_snapshot = canonical_pricing_snapshot(prices)
        row.candidate_endpoint_ids = [*row.candidate_endpoint_ids, endpoint]
        row.candidate_model_ids = [*row.candidate_model_ids, model]
    return broken


def _another_first(row: GatewayAuthorization) -> None:
    """Every copy of what the row let in has the row's own endpoint second."""
    _one_more("b/y@q/prepaid", "b/y")(row)
    prices = json.loads(row.pricing_snapshot or "")
    prices["candidates"].reverse()
    row.pricing_snapshot = canonical_pricing_snapshot(prices)
    row.candidate_endpoint_ids.reverse()
    row.candidate_model_ids.reverse()


def _a_member_more(*path: Any) -> Any:
    """Prices that bill as the row's do, and that no authorize writes."""
    def broken(row: GatewayAuthorization) -> None:
        prices = json.loads(row.pricing_snapshot or "")
        prices["candidates"][0]["tiers"] = [
            {"max_prompt_tokens": None, "rates": dict(prices["candidates"][0]["rates"])}]
        at: Any = prices
        for step in path:
            at = at[step]
        at["note"] = "x"
        row.pricing_snapshot = canonical_pricing_snapshot(prices)
    return broken


def _named_with_an_at(row: GatewayAuthorization) -> None:
    """The row's one endpoint is of the model b@y at q, and says as much of b at y@q."""
    _one_more("b@y@q/prepaid", "b@y")(row)
    prices = json.loads(row.pricing_snapshot or "")
    prices["candidates"] = prices["candidates"][1:]
    row.pricing_snapshot, row.endpoint_id = canonical_pricing_snapshot(prices), "b@y@q/prepaid"
    row.candidate_endpoint_ids, row.candidate_model_ids = row.candidate_endpoint_ids[1:], row.candidate_model_ids[1:]
    row.model_id, row.provider = "b", "y@q"


def _with(name: str, value: Any) -> Any:
    return lambda row: setattr(row, name, value)


def _fetched(row: GatewayAuthorization) -> None:
    """As a fetch is let in, which freezes its prices for a reason of its own."""
    prices = json.loads(row.pricing_snapshot or "")
    endpoint = "deepseek/fetch@deepseek/prepaid"
    prices["candidates"] = [{**prices["candidates"][0], "endpoint_id": endpoint}]
    row.model_id, row.provider, row.endpoint_id = "deepseek/fetch", "deepseek", endpoint
    row.candidate_model_ids, row.candidate_endpoint_ids = ["deepseek/fetch"], [endpoint]
    row.pricing_snapshot, row.stage_d_reason = canonical_pricing_snapshot(prices), FETCH_SNAPSHOT_REASON


# What no request that is marked was admitted with, and the member that tells.
NOT_ADMITTED_SO: dict[str, tuple[Any, str]] = {
    **{f"a member more in its prices{at}": (_a_member_more(*path), "pricing_snapshot") for at, path in {
        "": (), "' candidate": ("candidates", 0), "' rates": ("candidates", 0, "rates"),
        "' tier": ("candidates", 0, "tiers", 0), "' tier's rates": ("candidates", 0, "tiers", 0, "rates")}.items()},
    "its prices in other words": (_prices_in_other_words, "pricing_snapshot"), "a fetch": (_fetched, "pricing_snapshot"),
    **{f"{name} of {value!r:.40}": (_with(name, value), told or name) for name, value, told in (
        ("stage_d_reason", "speech", "pricing_snapshot"), ("native_batch_eligible", True, "pricing_snapshot"),
        ("video_pricing_snapshot", "{}", "pricing_snapshot"),
        ("stage_d_prompt_tokens", None, None), ("stage_d_prompt_tokens", -1, None),
        ("stage_d_max_output_tokens", None, None), ("stage_d_max_output_tokens", 0, None),
        ("gateway_request_id", "rlog_x", None), ("stage_d_boot_kid", None, None),
        *(("fastpath_end_of_life", text, None) for text in (
            None, "not-a-time", "2026-10-14T20:00:00+00:00", "2026-10-14T20:00:00.000000Z", "2026-10-14T20:00:00.5Z",
            "2026-10-14 20:00:00Z", "2026-13-14T20:00:00Z", "2026-10-14T20:00:00", "2026-10-14T20:00:00Z\n",
            "\u0662026-10-14T20:00:00Z")),
        ("key_reserved_microdollars", 5, None), ("rampart_fee_basis_points", 5, None),
        ("stage_d_prompt_tokens", 2**63, "a value"), ("stage_d_max_output_tokens", 2**64 + 1, "a value"),
        ("user_provided_model_revision", 2**63, "a value"),
        # A settle goes by these to a way of its own to be billed, and refuses what the
        # way does not take for good.
        ("idempotency_key", "tr-native-batch:x", None), ("idempotency_key", "partner:parasail-liberty-2.0:x", None),
        ("requested_model_id", "parasail/liberty-2.0", "idempotency_key"))},
}


@pytest.mark.parametrize("counts", [
    {"reasoning_tokens": 2**63}, {"reasoning_tokens": 2**64 + 1}, {"elapsed_seconds": 1e300},
    {"elapsed_seconds": 1e308}, {"first_token_seconds": 1e308},
], ids=["past an INT64", "past what JSON keeps", "a time of 300 digits", "the longest time", "the longest first token"])
@pytest.mark.parametrize("reaped", [False, True], ids=["open", "reaped at nothing"])
def test_a_settle_whose_counts_no_row_can_hold_is_never_asked_of_its_lease(
    lease: Lease, caplog: pytest.LogCaptureFixture, counts: dict[str, Any], reaped: bool,
) -> None:
    """Nor kept at no cost, where its hold was reaped with nothing delivered."""
    marked = Marked()
    if reaped:
        _ended(REAPED_AT, refunded=True)(marked.database.gateway_authorizations[marked.id])
        marked.before = marked.held()
    assert _refused(marked, **counts).status_code == 503 and not lease.settles() and not marked.written()
    (told,) = [each.getMessage() for each in caplog.records if each.levelno == logging.ERROR]
    assert told == f"fastpath marked settle makes no generation that can be kept authorization_id={marked.id}"
    if reaped:
        marked.settle()
        assert marked.row().finalized_generation_id is not None and len(marked.database.generation_records) == 1


def test_the_values_that_the_auditor_can_write() -> None:
    fits = fits_a_row
    assert fits({"a": [1, {"b": (2**63 - 1, -2**63, True, None, "9" * 40, "\x00\U0001f600", 1e300, b"x")}]})
    for value in (2**63, -2**63 - 1, float("inf"), float("nan"), "a\ud800"):
        for held in (value, [value], {"a": {"b": [0, value]}}, (0, value)):
            assert not fits(held)
    assert not fits({"\ud800": 1})


def test_a_record_names_what_served_it_as_a_pair_that_its_row_let_in(lease: Lease) -> None:
    """A model's name can have an @, so one text can name two pairs."""
    row = Marked().row()
    _one_more("b@y@q/prepaid", "b@y")(row)
    for model, provider, why in (("b@y", "q", None), ("b", "y@q", "generation")):
        served = Generation(
            id="gen-1", request_id="req-1", workspace_id=WORKSPACE, key_hash="key", app="app", provider_name="Q",
            provider=provider, model=model, usage_type=UsageType.CREDITS, tokens_prompt=1, tokens_completion=1,
            total_cost_microdollars=2, finish_reason="stop", status="success", speed_tokens_per_second=0.0,
            streamed=True, created_at=row.created_at)
        assert fastpath_settle._unrecordable(row, served, 2) == why
        # Nor is its charge another than its generation's.
        assert fastpath_settle._unrecordable(row, served, 3) == (why or "charge")


def test_a_request_that_froze_its_prices_for_another_reason_is_no_marked_one(lease: Lease) -> None:
    """Its reason alone tells."""
    fetch = Marked().row()
    _fetched(fetch)
    assert billing_pricing_snapshot(fetch) is not None and not_admitted_so(fetch) == ["pricing_snapshot"]
    assert not_admitted_so(replace(fetch, stage_d_reason="ok")) == []


def _payload(**changes: Any) -> Any:
    """Change members of a stored row's payload, and leave its columns and its form."""
    def changed(row: dict[str, Any]) -> None:
        payload = {**json.loads(row["payload"]), **changes}
        row["payload"] = json_body({name: value for name, value in payload.items() if value is not _GONE})
    return changed


def _text(change: Any) -> Any:
    """Change how a stored row's payload is written out."""
    return lambda row: row.update(payload=change(row["payload"]))


def _column(name: str, value: Any) -> Any:
    return lambda row: row.update({name: value})


def _both(name: str, value: Any) -> Any:
    return lambda row: (_payload(**{name: value})(row), row.update({name: value}))


def _admitted(broken: Any) -> Any:
    """Both a row's payload and its columns say that it was admitted as `broken` has it."""
    def changed(row: dict[str, Any]) -> None:
        authorization = _authorization_from_payload(row["payload"])
        broken(authorization)
        row.update(payload=_authorization_payload_json(authorization), model_id=authorization.model_id,
                   **{name: getattr(authorization, name) for name in (
                       "provider", "pricing_snapshot", "stage_d_boot_kid", "gateway_request_id")})
    return changed


_GONE = object()
REAPED_AT, REAPED_TEXT = dt.datetime(2026, 10, 1, tzinfo=dt.UTC), "2026-10-01T00:00:00Z"
# What the third heartbeat leaves in a row's columns, and what its end makes of them.
A_HEARTBEAT = {
    "heartbeat_seq": 3, "heartbeat_at": REAPED_AT, "heartbeat_hash": "h", "started_at": REAPED_AT, "delivered_usage": "{}",
    "selected_endpoint_id": "b/y@q/prepaid"}
ITS_TEXT = {**A_HEARTBEAT, "heartbeat_at": REAPED_TEXT, "started_at": REAPED_TEXT}


ITS_OWN = "the row's own generation"


def _ended(zero_reap_at: Any = None, column: str | None = None, *, refunded: bool = False, **changes: Any) -> Any:
    """Both a row's payload and its columns say that a settle ended it, or a refund,
    but for `changes`. `column` is its generation's, which few ends write."""
    def changed(row: dict[str, Any]) -> None:
        ended = _authorization_from_payload(row["payload"])
        served: Any = SimpleNamespace(
            id=generation_id_for_authorization(ended.id) if column in (None, ITS_OWN) else column,
            model=ended.model_id, provider=ended.provider, region=ended.region, tokens_prompt=9,
            tokens_completion=4, reasoning_tokens=1, cached_input_tokens=2, gateway_request_id=None)
        ended.record_finalization(
            success=not refunded, actual_microdollars=3, selected_usage_type=UsageType.CREDITS,
            generation=None if refunded else served)
        if column is not None:
            ended.record_zero_reap_generation(served)
        for name, value in changes.items():
            setattr(ended, name, value)
        row.update(
            payload=_authorization_payload_json(ended), settled=True, zero_reap_at=zero_reap_at,
            finalization_outcome=ended.finalization_outcome, finalized_generation_id=column and served.id,
            finalized_cost_microdollars=ended.finalized_cost_microdollars)
    return changed


# What is wrong with a row, and the members that the error names.
NOT_AS_WRITTEN: dict[str, tuple[Any, str]] = {
    **{name: (_column(name, "another"), name) for name in (
        "workspace_id", "key_hash", "model_id", "provider", "usage_type", "idempotency_fingerprint",
        "pricing_snapshot", "stage_d_boot_kid", "invocation_nonce")},
    "reservation_id": (_column("reservation_id", "another"), "credit_reservation_id"),
    "estimated_microdollars": (_column("estimated_microdollars", 1), "estimated_microdollars"),
    "created_at": (_column("created_at", REAPED_AT), "created_at"),
    "a column's finer time": (lambda row: row.update(created_at=DatetimeWithNanoseconds.from_rfc3339(
        _payload_timestamp(row["created_at"]).partition(".")[0].rstrip("Z") + ".123456789Z")), "created_at"),
    "a payload's id": (_payload(id="gwa-another"), "id"),
    "a payload's time": (_payload(created_at="2026-10-01T00:00:00Z"), "created_at"),
    "no payload's time": (_payload(created_at=_GONE), "created_at"),
    "a request id in one place": (_column("gateway_request_id", "rlog_" + "a" * 32), "gateway_request_id"),
    "a request id in the other": (_payload(gateway_request_id="rlog_" + "a" * 32), "gateway_request_id"),
    "a member that no request has": (_payload(note="x"), "note"),
    **{f"a column's own {name}": (_payload(**{name: value}), name) for name, value in (
        ("lease_id", LEASE_ID), ("zero_reap_at", "2026-10-01T00:00:00Z"))},
    "a member spelled out at its default": (_payload(custom_model_id=None), "custom_model_id"),
    "an empty list spelled out": (_payload(tags={}), "tags"),
    "no lease": (_column("lease_id", None), "lease_id"),
    "no envelope": (_payload(fastpath_envelope=_GONE), "fastpath_envelope"),
    "an empty envelope": (_payload(fastpath_envelope=""), "fastpath_envelope"),
    "no text for an envelope": (_payload(fastpath_envelope=["sealed"]), "fastpath_envelope"),
    "a settlement of another kind": (_payload(settlement="spend_lease"), "settlement"),
    "not a number": (_payload(stage_d_prompt_tokens=float("nan")), "stage_d_prompt_tokens"),
    # A member of another kind, also where its column would not tell, or has none.
    **{f"{name} is {value!r}": (_payload(**{name: value}), name) for name, value in (
        ("idempotency_key", 5), ("stage_d_reason", True), ("stage_d_prompt_tokens", "8"), ("stage_d_prompt_tokens", 8.0),
        ("stage_d_max_output_tokens", True), ("native_batch_eligible", 0), ("key_reserved_microdollars", False),
        ("rampart_fee_basis_points", ""), ("app_markup_basis_points", None), ("candidate_endpoint_ids", None),
        ("candidate_endpoint_ids", "a"), ("candidate_model_ids", [5]), ("tags", [["a", "b"]]), ("usage_type", "credits"),
        ("settlement", None), ("estimated_microdollars", "5"))},
    # A payload that says true, or 3.0, of a column's 1 or 3.
    "true for one": (lambda row: (row.update(estimated_microdollars=1), _payload(estimated_microdollars=True)(row)),
                     "estimated_microdollars"),
    "a fraction for a whole": (
        lambda row: _payload(estimated_microdollars=float(row["estimated_microdollars"]))(row), "estimated_microdollars"),
    # A heartbeat writes its columns alone, and the row's end what they have.
    "a heartbeat that its open payload tells": (_both("heartbeat_seq", 3), "heartbeat_seq"),
    **{f"a heartbeat of no {name}": (lambda row, name=name: row.update({**A_HEARTBEAT, name: None}), "heartbeat_seq")
       for name in ("heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at", "selected_endpoint_id",
                    "delivered_usage")},
    **{f"no heartbeat but its {name}": (_column(name, value), "heartbeat_seq")
       for name, value in A_HEARTBEAT.items()},
    "a heartbeat that its end does not tell": (
        lambda row: (_ended(**{**ITS_TEXT, "heartbeat_seq": 2})(row), row.update(A_HEARTBEAT)), "heartbeat_seq"),
    # The endpoints that a row lets in are those it froze prices for, each with its model.
    **{f"let in: {name}": (_admitted(broken), "candidate_endpoint_ids") for name, broken in {
        "none": _no_candidates, "no models": _no_models, "a model too few": _a_model_too_few,
        "another model beside it": _another_model_beside_it, "another before it": _one_before_it,
        "prices for one more": _prices_for_one_more, "prices in another order": _prices_in_another_order,
        "another provider": _with("provider", "another"), "no prices": _with("pricing_snapshot", None),
        "prices for nothing": _with("pricing_snapshot", "{}"), "prices of no form": _with("pricing_snapshot", "x"),
        "its workspace's own key": _one_more("b/y@q/byok", "b/y"), "no model": _one_more("@q/prepaid", ""),
        "a provider of no name": _one_more("b/y@/prepaid", "b/y"), "its own endpoint second": _another_first,
        "a model by the half of its name": _named_with_an_at}.items()},
    **{f"admitted with {name}": (_admitted(broken), why) for name, (broken, why) in NOT_ADMITTED_SO.items()},
    # An open row has its authorize's own text, and any that has ended Spanner's.
    "open in another order": (_text(lambda text: json.dumps(
        dict(reversed(json.loads(text).items())), separators=(",", ":"))), "payload"),
    "open with spaces": (_text(lambda text: json.dumps(json.loads(text), sort_keys=True)), "payload"),
    "open with a member twice": (_text(lambda text: '{"id":"gwa-first",' + text[1:]), "payload"),
    "ended with a member twice": (lambda row: (_ended()(row), _text(lambda text: '{"id":"gwa-first",' + text[1:])(row)),
                                  "payload"),
    # Ends that no write makes.
    "settled by its column": (_column("settled", True), "settled"),
    "settled by its payload": (_payload(settled=True), "settled, finalization_outcome"),
    "settled by both and nothing else": (_both("settled", True), "finalization_outcome"),
    "open with an outcome": (_both("finalization_outcome", "settled"), "finalization_outcome"),
    "open with a cost": (_both("finalized_cost_microdollars", 0), "finalization_outcome"),
    "open with a generation": (_payload(finalized_generation_id="gen-1"), "finalization_outcome"),
    "open and served": (_payload(finalized_model_id="a/x"), "finalization_outcome"),
    "open and served in a region": (_payload(finalized_region="us-central1"), "finalization_outcome"),
    "open and reaped": (_column("zero_reap_at", REAPED_AT), "finalization_outcome"),
    "ended with a member not told": (lambda row: (_ended()(row), _payload(settlement=_GONE)(row)), "settlement"),
    "ended in no way there is": (_ended(finalization_outcome="released"), "finalization_outcome"),
    "ended with no outcome": (_ended(finalization_outcome=None), "finalization_outcome"),
    "settled by a key of its own": (_ended(finalized_usage_type="BYOK"), "finalization_outcome"),
    "settled at no cost told": (_ended(finalized_cost_microdollars=None), "finalization_outcome"),
    "settled at less than nothing": (_ended(finalized_cost_microdollars=-1), "finalization_outcome"),
    "settled at true": (_ended(finalized_cost_microdollars=True), "finalized_cost_microdollars"),
    "settled with no generation": (_ended(finalized_generation_id=None), "finalization_outcome"),
    "settled with a generation of no name": (_ended(finalized_generation_id=""), "finalization_outcome"),
    "settled with no tokens told": (_ended(finalized_output_tokens=None), "finalization_outcome"),
    "settled with less than no tokens": (_ended(finalized_cached_input_tokens=-1), "finalization_outcome"),
    "settled by a model not let in": (_ended(finalized_model_id="b/y"), "finalization_outcome"),
    "settled by a model by the half of its name": (
        lambda row: (_admitted(_one_more("b@y@q/prepaid", "b@y"))(row),
                     _ended(finalized_model_id="b", finalized_provider="y@q")(row)), "finalization_outcome"),
    "settled by a provider not let in": (_ended(finalized_provider="another"), "finalization_outcome"),
    # Its generation is another customer's to read.
    "settled with another's generation": (_ended(finalized_generation_id="gen-1"), "finalization_outcome"),
    "reaped at nothing and then settled with another's": (
        _ended(REAPED_AT, "gen-1", refunded=True), "finalization_outcome"),
    "settled in another region": (_ended(finalized_region="europe-west4"), "finalization_outcome"),
    "settled with its generation's column": (_ended(column=ITS_OWN), "finalized_generation_id"),
    "settled and reaped at nothing": (_ended(REAPED_AT, ITS_OWN), "finalization_outcome"),
    "settled at no cost and reaped at nothing": (
        _ended(REAPED_AT, ITS_OWN, finalized_cost_microdollars=0), "finalization_outcome"),
    "refunded by another word": (_ended(refunded=True, finalization_outcome="settled"), "finalization_outcome"),
    "refunded at a cost": (_ended(refunded=True, finalized_cost_microdollars=3), "finalization_outcome"),
    "refunded with a generation": (_ended(
        finalization_outcome="refunded", finalized_cost_microdollars=0), "finalization_outcome"),
    "refunded with tokens": (_ended(refunded=True, finalized_input_tokens=9), "finalization_outcome"),
    "refunded by another model": (_ended(refunded=True, finalized_model_id="b/y"), "finalization_outcome"),
    "refunded in another region": (_ended(refunded=True, finalized_region="europe-west4"), "finalization_outcome"),
    "reaped at nothing at a cost": (_ended(
        REAPED_AT, ITS_OWN, refunded=True, finalized_cost_microdollars=3), "finalization_outcome"),
    "a reaped one's generation in its payload alone": (
        lambda row: (_ended(REAPED_AT, ITS_OWN, refunded=True)(row), row.update(finalized_generation_id=None)),
        "finalized_generation_id"),
    "a reaped one's generation in its column alone": (
        lambda row: (_ended(REAPED_AT, refunded=True)(row), row.update(finalized_generation_id="gen-1")),
        "finalized_generation_id"),
    "settled at another cost": (
        lambda row: (_ended()(row), row.update(finalized_cost_microdollars=999)), "finalized_cost_microdollars"),
    "settled with another outcome": (
        lambda row: (_ended()(row), row.update(finalization_outcome="reaped_snapshot")), "finalization_outcome"),
    **{f"a payload of {payload!r:.20}": (_column("payload", payload), "payload") for payload in (
        None, "", "{", "[]", "null", '[["id", "x"]]', "[" * 100_000)},
    "a payload of nothing": (_column("payload", "{}"), "estimated_microdollars, id, key_hash, model_id, provider, usage_type, workspace_id"),
}


@pytest.mark.parametrize(("damage", "members"), NOT_AS_WRITTEN.values(), ids=NOT_AS_WRITTEN)
def test_a_marked_row_that_is_not_as_it_is_written_is_a_retry(
    lease: Lease, caplog: pytest.LogCaptureFixture, damage: Any, members: str,
) -> None:
    """The auditor holds the record to both the row's columns and its payload, and
    the lease has charged it by then. The older wire answers a refund and a retry of
    a row that has ended by the row alone."""
    marked = Marked()
    damage(marked.database.gateway_authorizations[marked.id])
    marked.before = marked.held()
    for terminal in (gateway.settle_gateway, gateway.refund_gateway):
        caplog.clear()
        with pytest.raises(HTTPException) as caught:
            asyncio.run(terminal(_request(), marked.body(), settings()))
        assert caught.value.status_code == 503 and _reason(caplog) == "authorization_unreadable"
        (told,) = [each.getMessage() for each in caplog.records if each.levelno == logging.ERROR]
        assert told == (f"gateway authorization {marked.id} cannot be read: "
                        f"marked authorization is not as it was written: {members}")
    assert not lease.seen[1:] and not marked.written() and not marked.database.settle_outbox


@pytest.mark.parametrize("beats", [{}, A_HEARTBEAT], ids=["no heartbeat", "a heartbeat"])
def test_a_marked_row_of_a_heartbeat_before_the_first_is_a_retry(
    lease: Lease, caplog: pytest.LogCaptureFixture, beats: dict[str, Any],
) -> None:
    marked = Marked()
    marked.database.gateway_authorizations[marked.id].update({**beats, "heartbeat_seq": -1})
    with pytest.raises(HTTPException) as caught:
        asyncio.run(gateway.settle_gateway(_request(), marked.body(), settings()))
    assert caught.value.status_code == 503 and _reason(caplog) == "authorization_unreadable"
    assert "not as it was written: heartbeat_seq" in caplog.text and not lease.seen[1:]


@pytest.mark.parametrize("ended", [
    _ended(), _ended(finalization_outcome="reaped_snapshot"), _ended(finalized_cost_microdollars=0),
    _ended(refunded=True), _ended(REAPED_AT, refunded=True), _ended(REAPED_AT, ITS_OWN, refunded=True),
    lambda row: (_admitted(_one_more("b@y@q/prepaid", "b@y"))(row),
                 _ended(finalized_model_id="b@y", finalized_provider="q")(row)),
    lambda row: (_ended()(row), _text(lambda text: json.dumps(json.loads(text), separators=(", ", ":")))(row)),
    lambda row: (row.update(A_HEARTBEAT), _ended(**ITS_TEXT)(row)),
], ids=["settled", "reaped at a heartbeat", "settled at nothing", "refunded", "reaped at nothing",
        "reaped at nothing and then settled", "by a model whose name has an @", "spelled as Spanner may", "after its heartbeats"])
def test_a_marked_row_reads_in_each_way_that_it_can_end(lease: Lease, ended: Any) -> None:
    marked = Marked()
    ended(marked.database.gateway_authorizations[marked.id])
    assert marked.row().settled


def test_a_marked_row_tells_the_lease_that_admitted_it(lease: Lease) -> None:
    """Which no payload has, and no other row tells."""
    marked, unmarked = Marked(), Marked(mark=None)
    assert (marked.row().lease_mark, marked.row().lease_id) == ("settle", LEASE_ID)
    assert (unmarked.row().lease_mark, unmarked.row().lease_id) == (None, None)
    assert unmarked.database.gateway_authorizations[unmarked.id]["lease_id"] == LEASE_ID
    for row in (marked, unmarked):
        payload = json.loads(row.database.gateway_authorizations[row.id]["payload"])
        assert "lease_id" not in payload and payload.get("lease_mark") == row.row().lease_mark


# What leaves no envelope on a row.
UNSEALED = [name for name in NOT_AS_WRITTEN if name.startswith("a payload of") or name in {
    "no envelope", "an empty envelope", "no text for an envelope"}]


# What says that a row is another request's, or another's, or has another mark, in one
# of its two places.
NOT_ITS_OWN = {
    **{name: NOT_AS_WRITTEN[name][0] for name in ("workspace_id", "key_hash", "reservation_id", "a payload's id")},
    **{f"a payload's {name}": _payload(**{name: "another"}) for name in (
        "workspace_id", "key_hash", "credit_reservation_id")},
    "no payload's credit_reservation_id": _payload(credit_reservation_id=_GONE),
    "a mark in its column alone": _column("lease_mark", "settle"),
    "a mark in its payload alone": _payload(lease_mark="settle"),
    "no text for a mark in its payload": _payload(lease_mark=0),
}


def test_an_unmarked_row_reads_as_it_did(lease: Lease) -> None:
    assert len(UNSEALED) == 11
    for name, (damage, _told) in NOT_AS_WRITTEN.items():
        if name in UNSEALED or name in NOT_ITS_OWN:
            continue
        marked = Marked(mark=None)
        damage(marked.database.gateway_authorizations[marked.id])
        assert marked.store.get_gateway_authorization(marked.id) is not None


@pytest.mark.parametrize(
    "damage", [NOT_AS_WRITTEN[name][0] for name in UNSEALED] + list(NOT_ITS_OWN.values()), ids=[*UNSEALED, *NOT_ITS_OWN])
def test_a_leased_row_with_no_envelope_or_another_ones_name_is_never_settled(
    lease: Lease, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, damage: Any,
) -> None:
    """Its column says that a lease holds its money, and the workspace would be
    charged for it beside the lease, as another row's hold would be given back for
    it. Its intent waits for the row to be mended, however often it is tried."""
    unmarked = Marked(mark=None)
    damage(unmarked.database.gateway_authorizations[unmarked.id])
    unmarked.before = unmarked.held()
    for terminal in (gateway.settle_gateway, gateway.refund_gateway):
        caplog.clear()
        with pytest.raises(HTTPException) as caught:
            asyncio.run(terminal(_request(), unmarked.body(), settings()))
        assert caught.value.status_code == 503 and _reason(caplog) == "authorization_unreadable"
        assert f"gateway authorization {unmarked.id} cannot be read: " in caplog.text
    assert not unmarked.written()
    left, lease.down = Marked(mark=None), True
    assert left.settle()["disposition"] == "intent_durable"
    rows, credit = copy.deepcopy(left.database.gateway_authorizations), _credit(left.database)
    damage(left.database.gateway_authorizations[left.id])
    damaged = copy.deepcopy(left.database.gateway_authorizations)
    lease.down, lease.seen = False, []
    (intent,) = left.database.settle_outbox.values()
    intent["attempts"] = 7
    for _ in range(2):
        with claim_time_at(dt.datetime(2030, 1, 1, 23, 30, tzinfo=dt.UTC)):
            assert _drain(left) == "pending"
        (intent,) = left.database.settle_outbox.values()
        assert intent["attempts"] == 7 and _instant(intent["next_attempt_at"]) == _instant("2030-01-02T00:30:00Z")
    assert left.database.gateway_authorizations == damaged and _credit(left.database) == credit
    assert not left.database.generation_records and not lease.seen
    left.database.gateway_authorizations.update(rows)
    assert _drain(left) == "done" and len(lease.settles()) == len(left.database.generation_records) == 1


def test_a_settle_at_a_route_that_is_gone_lifts_no_hold_on_its_provider(
    lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Such a settle is a retry from before: its provider may have run dry since."""
    marked = Marked()
    lifted: list[str] = []
    monkeypatch.setattr(gateway.ROUTING_STATE, "release_provider_funding", lifted.append)
    marked.settle()
    assert lifted == [marked.authorized["provider"]]
    gone = catalog.MODEL_ENDPOINTS[marked.authorized["endpoint_id"]]
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, gone.id)
    marked.settle()
    # One that the catalog keeps for the settles of what it let in is gone too.
    monkeypatch.setitem(catalog_registry.DELISTED_CHAT_SETTLEMENT_ROUTES, gone.id, (catalog.MODELS[gone.model_id], gone))
    marked.settle()
    assert lifted == [marked.authorized["provider"]] and len(lease.settles()) == 3


@pytest.mark.parametrize("mark", ["settle", "settle,hb"], ids=["settle_mark", "heartbeat_mark"])
@pytest.mark.parametrize("kept", [False, True], ids=["gone", "kept for its settles"])
@pytest.mark.parametrize("others", [False, True], ids=["alone", "one of two"])
@pytest.mark.parametrize("recorded", ["nothing", "it", "another"])
def test_a_settle_at_a_route_that_is_gone_is_taken_where_no_heartbeat_names_another(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, recorded: str, others: bool,
    kept: bool, mark: str,
) -> None:
    """A stream's heartbeats name the endpoint that its settle does, from before its
    head, so one that is still on its way says nothing else. A settle that waited
    for one that was lost would wait until its ticket ended. For a second-marked
    row, the row's heartbeat columns stay as admission wrote them and the owner
    checks the retired endpoint against its hold's heartbeats."""
    marked = Marked(mark=mark)
    endpoint = marked.authorized["endpoint_id"]
    row = marked.database.gateway_authorizations[marked.id]
    if others:
        _admitted(_one_more("b/y@q/prepaid", "b/y"))(row)
    if recorded != "nothing":
        hb_endpoint = {"it": endpoint, "another": "b/y@q/prepaid"}[recorded]
        if mark == "settle":
            beaten(row, hb_endpoint)
        else:
            # Second-marked rows take no row heartbeats; the owner holds the endpoint.
            lease.heartbeat_endpoint = hb_endpoint
    if mark == "settle,hb":
        assert row["selected_endpoint_id"] is None and row["heartbeat_seq"] == 0 and row["delivered_usage"] is None
    marked.before = marked.held()
    gone = catalog.MODEL_ENDPOINTS[endpoint]
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, endpoint)
    if kept:
        monkeypatch.setitem(
            catalog_registry.DELISTED_CHAT_SETTLEMENT_ROUTES, endpoint, (catalog.MODELS[gone.model_id], gone))
    if recorded == "another":
        # The gateway's outbox gives up on a 400, and tries a 503 again.
        exc = _refused(marked)
        assert exc.status_code == 503 and exc.headers == {"Retry-After": "1"}
        assert _reason(caplog) == "endpoint_not_in_this_catalog"
        assert lease.winner is None and not marked.written()
        if mark == "settle":
            assert not lease.settles()
        else:
            assert len(lease.settles()) == 1 and lease.settles()[0]["Endpoint"] == endpoint
    else:
        assert marked.settle()["endpoint_id"] == endpoint and len(lease.settles()) == 1
        if mark == "settle":
            assert "Endpoint" not in lease.settles()[0]
        else:
            assert lease.settles()[0]["Endpoint"] == endpoint


@pytest.mark.parametrize("hb_case", ["another_endpoint", "no_heartbeat", "same_endpoint"])
def test_second_marked_settle_at_retired_endpoint_checks_owner_heartbeats(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, hb_case: str,
) -> None:
    """End-to-end through Python's heartbeat and older-wire settle with a fake owner:
    a second-marked stream that heartbeated on A and settles on retired B gets a
    retryable 503 and decides nothing; with no heartbeat or heartbeat on B, it is
    taken; and a still-listed endpoint omits Endpoint from the owner wire."""
    monkeypatch.delitem(catalog_registry.DELISTED_CHAT_SETTLEMENT_ROUTES, "b/y@q/prepaid", raising=False)
    marked = Marked(mark="settle,hb")
    endpoint_a = marked.authorized["endpoint_id"]
    endpoint_b = "b/y@q/prepaid"
    row = marked.database.gateway_authorizations[marked.id]
    _admitted(_one_more(endpoint_b, "b/y"))(row)

    hb_settings = settings(
        stage_d_heartbeat_enabled=True,
        fastpath_heartbeat_fields=True,
        fastpath_heartbeat_rules=True,
        fastpath_marked_heartbeats=True,
        fastpath_heartbeat_mark_workspaces=WORKSPACE,
    )
    if hb_case != "no_heartbeat":
        hb_endpoint = endpoint_a if hb_case == "another_endpoint" else endpoint_b
        hb_body = GatewayHeartbeatRequest(
            authorization_id=marked.id,
            seq=1,
            started_at_ms=1_760_400_000_000,
            selected_endpoint_id=hb_endpoint,
            usage=GatewayHeartbeatUsage(input_tokens=60, output_tokens=20),
            elapsed_ms=250,
            stream=True,
        )
        with shape_counts.heartbeat_compared(on=False) as compared:
            hb_reply = gateway._heartbeat_gateway_sync(
                _request(), hb_body, hb_settings, b"{}", compared,
            )
        assert hb_reply["accepted"] is True and lease.heartbeat_endpoint == hb_endpoint
    # Row heartbeat columns stay untouched as admission wrote them.
    assert row["selected_endpoint_id"] is None and row["heartbeat_seq"] == 0 and row["delivered_usage"] is None
    marked.before = marked.held()

    # Endpoint B is not listed in the catalog (retired).
    assert catalog.endpoint_for_id(endpoint_b) is None
    if hb_case == "another_endpoint":
        exc = _refused(marked, selected_endpoint=endpoint_b)
        assert exc.status_code == 503 and exc.headers == {"Retry-After": "1"}
        assert _reason(caplog) == "endpoint_not_in_this_catalog"
        assert lease.winner is None and not marked.written()
        assert len(lease.settles()) == 1 and lease.settles()[0]["Endpoint"] == endpoint_b
    else:
        told = marked.settle(selected_endpoint=endpoint_b)
        assert (told["model"], told["provider"], told["endpoint_id"]) == ("b/y", "q", endpoint_b)
        assert lease.winner is not None and len(lease.settles()) == 1
        assert lease.settles()[0]["Endpoint"] == endpoint_b
        assert not marked.written()

    # When the settled endpoint is still listed in the catalog, Endpoint is omitted.
    if hb_case == "another_endpoint":
        told_a = marked.settle(selected_endpoint=endpoint_a)
        assert told_a["endpoint_id"] == endpoint_a and lease.winner is not None
        assert "Endpoint" not in lease.settles()[-1]


@pytest.mark.parametrize("failure", ["failed", "down"])
def test_second_marked_settle_with_endpoint_owner_unreachable_returns_503_and_decides_nothing(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str,
) -> None:
    """When the front door cannot have the owner decide a settle carrying Endpoint
    (it refuses the drain-log append and answers failed, or no front door answers),
    Python answers the retryable 503 and writes or decides nothing on the row."""
    caplog.set_level(logging.INFO)
    monkeypatch.delitem(catalog_registry.DELISTED_CHAT_SETTLEMENT_ROUTES, "b/y@q/prepaid", raising=False)
    marked = Marked(mark="settle,hb")
    endpoint_a = marked.authorized["endpoint_id"]
    endpoint_b = "b/y@q/prepaid"
    row = marked.database.gateway_authorizations[marked.id]
    _admitted(_one_more(endpoint_b, "b/y"))(row)
    lease.heartbeat_endpoint = endpoint_a
    marked.before = marked.held()

    if failure == "failed":
        lease.instead = {"Status": "failed"}
    else:
        lease.down = True

    with pytest.raises(HTTPException) as caught:
        asyncio.run(gateway.settle_gateway(_request(), marked.body(selected_endpoint=endpoint_b), settings()))
    assert caught.value.status_code == 503 and caught.value.headers == {"Retry-After": "1"}
    assert _reason(caplog) == "lease_undecided"
    assert lease.winner is None and not marked.written()
    assert not marked.row().settled and not marked.database.settle_outbox
    if failure == "failed":
        assert len(lease.settles()) == 1 and lease.settles()[0]["Endpoint"] == endpoint_b
        assert any(r.getMessage().startswith("billing.settle_frontdoor_failed ") for r in caplog.records)


@pytest.mark.parametrize("hb_case", ["no_heartbeat", "another_endpoint"])
def test_second_marked_settle_at_retired_129_char_endpoint(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, hb_case: str,
) -> None:
    """A frozen 129-character endpoint retired from the catalog is sent verbatim on
    the older-wire settle for a second-marked row: taken with no heartbeat endpoint,
    refused with 503 when the hold's heartbeats named another endpoint. Heartbeats
    keep their 128-character limit."""
    model_114 = f"made-up/{'m' * 106}"
    endpoint_129 = f"{model_114}@openai/prepaid"
    assert len(model_114) == 114 and len(endpoint_129) == 129
    monkeypatch.delitem(catalog_registry.DELISTED_CHAT_SETTLEMENT_ROUTES, endpoint_129, raising=False)
    assert catalog.endpoint_for_id(endpoint_129) is None

    marked = Marked(mark="settle,hb")
    endpoint_a = marked.authorized["endpoint_id"]
    row = marked.database.gateway_authorizations[marked.id]
    _admitted(_one_more(endpoint_129, model_114))(row)

    # Heartbeats keep their 128-character limit.
    with pytest.raises(ValidationError):
        GatewayHeartbeatRequest(
            authorization_id=marked.id,
            seq=1,
            started_at_ms=1_760_400_000_000,
            selected_endpoint_id=endpoint_129,
            usage=GatewayHeartbeatUsage(input_tokens=60, output_tokens=20),
            elapsed_ms=250,
            stream=True,
        )

    if hb_case == "another_endpoint":
        hb_settings = settings(
            stage_d_heartbeat_enabled=True,
            fastpath_heartbeat_fields=True,
            fastpath_heartbeat_rules=True,
            fastpath_marked_heartbeats=True,
            fastpath_heartbeat_mark_workspaces=WORKSPACE,
        )
        hb_body = GatewayHeartbeatRequest(
            authorization_id=marked.id,
            seq=1,
            started_at_ms=1_760_400_000_000,
            selected_endpoint_id=endpoint_a,
            usage=GatewayHeartbeatUsage(input_tokens=60, output_tokens=20),
            elapsed_ms=250,
            stream=True,
        )
        with shape_counts.heartbeat_compared(on=False) as compared:
            hb_reply = gateway._heartbeat_gateway_sync(_request(), hb_body, hb_settings, b"{}", compared)
        assert hb_reply["accepted"] is True and lease.heartbeat_endpoint == endpoint_a
    assert row["selected_endpoint_id"] is None and row["heartbeat_seq"] == 0 and row["delivered_usage"] is None
    marked.before = marked.held()

    if hb_case == "another_endpoint":
        exc = _refused(marked, selected_endpoint=endpoint_129)
        assert exc.status_code == 503 and exc.headers == {"Retry-After": "1"}
        assert _reason(caplog) == "endpoint_not_in_this_catalog"
        assert lease.winner is None and not marked.written()
        assert len(lease.settles()) == 1 and lease.settles()[0]["Endpoint"] == endpoint_129
    else:
        told = marked.settle(selected_endpoint=endpoint_129)
        assert (told["model"], told["provider"], told["endpoint_id"]) == (model_114, "openai", endpoint_129)
        assert lease.winner is not None and len(lease.settles()) == 1
        assert lease.settles()[0]["Endpoint"] == endpoint_129
        assert not marked.written()


@pytest.mark.parametrize("recorded", ["nothing", "it", "another"])
def test_a_settle_names_a_second_route_that_is_gone(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, recorded: str,
) -> None:
    """A gateway that does not know which endpoint served names the first, so one
    that names another knows, and needs no heartbeat to say so."""
    monkeypatch.delitem(catalog_registry.DELISTED_CHAT_SETTLEMENT_ROUTES, "b/y@q/prepaid", raising=False)
    marked = Marked()
    row = marked.database.gateway_authorizations[marked.id]
    _admitted(_one_more("b/y@q/prepaid", "b/y"))(row)
    if recorded != "nothing":
        beaten(row, {"it": "b/y@q/prepaid", "another": marked.authorized["endpoint_id"]}[recorded])
    marked.before = marked.held()
    if recorded == "another":
        assert _refused(marked, selected_endpoint="b/y@q/prepaid").status_code == 503
        assert _reason(caplog) == "endpoint_not_in_this_catalog" and not lease.settles()
    else:
        told = marked.settle(selected_endpoint="b/y@q/prepaid")
        assert (told["model"], told["provider"], len(lease.settles())) == ("b/y", "q", 1)
    assert not marked.written()


@pytest.mark.parametrize("recorded", ["nothing", "another"])
def test_a_settle_after_a_reap_at_nothing_names_a_route_that_is_gone(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, recorded: str,
) -> None:
    """No heartbeat comes to a row that has ended, so a retry would never end, and
    it costs nothing at any endpoint."""
    marked = Marked()
    endpoint, row = marked.authorized["endpoint_id"], marked.database.gateway_authorizations[marked.id]
    _admitted(_one_more("b/y@q/prepaid", "b/y"))(row)
    if recorded == "another":
        beaten(row, "b/y@q/prepaid")
    _reaped(marked)
    monkeypatch.delitem(catalog.MODEL_ENDPOINTS, endpoint)
    told, ended = marked.settle(), marked.row()
    assert told["cost_microdollars"] == 0 and ended.finalized_generation_id == generation_id_for_authorization(marked.id)
    assert f"{ended.finalized_model_id}@{ended.finalized_provider}/prepaid" == endpoint and not lease.settles()


def test_a_refund_of_a_marked_row_is_as_it_was(lease: Lease) -> None:
    marked = Marked()
    data = gateway._settle_gateway_authorization(
        marked.body(status="error", error_status=502, error_type="provider_error"), success=False,
        settings=settings())["data"]
    assert data["finalization_outcome"] == "refunded" and marked.row().finalization_outcome == "refunded"
    assert [row["status"] for row in marked.database.settle_outbox.values()] == ["done"]
    # A settle after it is told so, and asks nothing.
    assert marked.settle() == data and not lease.settles()


def test_the_gate_is_told_of_a_marked_settle_that_the_front_door_failed(
    lease: Lease, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    marked = Marked()
    lease.instead = {"Status": "failed"}
    request = _request()
    with pytest.raises(HTTPException) as caught:
        asyncio.run(gateway.settle_gateway(request, marked.body(), settings()))
    assert caught.value.status_code == 503
    assert [r.name for r in caplog.records if r.getMessage().startswith("billing.settle_frontdoor_failed ")] == [
        "trusted_router.routes.settlements"]


# -- the intents that a marked row can have ------------------------------------


def _drain(marked: Marked) -> str:
    """The status of the row's one intent after a pass of the drain."""
    (intent,) = marked.database.settle_outbox.values()
    intent["next_attempt_at"] = "2020-01-01T00:00:00Z"
    settle_outbox_drain.drain_settle_outbox(10)
    (intent,) = marked.database.settle_outbox.values()
    return str(intent["status"])


def _refund(marked: Marked) -> dict[str, Any]:
    body = marked.body(status="error", error_status=502, error_type="provider_error")
    return gateway._settle_gateway_authorization(body, success=False, settings=settings())["data"]


def test_a_refund_whose_settle_won_is_done_with_nothing_written(lease: Lease) -> None:
    """Its answer stays pending until the auditor has written the winner, also once
    the drain is done with its intent."""
    marked = Marked()
    won = marked.settle()
    data = _refund(marked)
    assert (data["disposition"], data["settled"], data["already_settled"]) == ("intent_durable", False, False)
    assert _drain(marked) == "done"
    assert not marked.row().settled and not marked.database.generation_records
    assert _refund(marked) == data
    marked.write_winner(lease.settles()[0])
    assert _refund(marked)["cost_microdollars"] == won["cost_microdollars"]


@pytest.mark.parametrize(("cost", "outcome"), [(3, "already_settled_with_charge"), (0, "already_released_free")])
@pytest.mark.parametrize("closed", [False, True])
def test_a_refund_is_done_as_the_row_of_the_settle_that_won_will_say(
    lease: Lease, closed: bool, cost: int, outcome: str,
) -> None:
    marked = Marked()
    lease.instead_refund = (
        {"Status": "settled", "Outcome": "settled", "Cost": cost, "CostKnown": True} if closed
        else {"Status": "won", "Kind": "settle", "Charge": cost})
    _refund(marked)
    intent = settle_outbox_drain.spanner_settle_outbox().get(marked.id, "refund")
    assert intent is not None and settle_outbox_apply.apply_frozen_settle(intent) == outcome
    written = replace(
        marked.row(), settled=True, finalization_outcome="settled", finalized_cost_microdollars=cost)
    assert settle_outbox_apply._leased_ended_already(written, success=False) == outcome
    assert _drain(marked) == "done"


def test_a_refund_whose_settle_is_written_as_it_asks_is_told_the_charge(
    lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    marked = Marked()
    won = marked.settle()
    _refund(marked)
    assert _drain(marked) == "done"
    read, reads = marked.store.get_gateway_authorization, 0

    def written_meanwhile(authorization_id: str) -> Any:
        nonlocal reads
        reads += 1
        if reads == 2:
            marked.write_winner(lease.settles()[0])
        return read(authorization_id)

    monkeypatch.setattr(marked.store, "get_gateway_authorization", written_meanwhile)
    data = _refund(marked)
    assert reads > 1 and data["disposition"] == "already_finalized"
    assert data["cost_microdollars"] == won["cost_microdollars"]


@pytest.mark.parametrize("mark", ["settle", None])
def test_an_open_row_whose_refunds_intent_has_ended(lease: Lease, mark: str | None) -> None:
    """An unmarked one is answered as before marks."""
    marked = Marked(mark=mark)
    lease.instead_refund = {"Status": "recorded"}
    assert _refund(marked)["disposition"] == "intent_durable"
    (intent,) = marked.database.settle_outbox.values()
    intent["status"] = "dead"
    data = _refund(marked)
    assert (data["disposition"], data["already_settled"]) == ("intent_durable", mark is None)


def test_a_refund_that_is_answered_with_a_winner_of_no_kind_is_asked_again(lease: Lease) -> None:
    """Nobody is known to write such a hold's records, so its intent stays."""
    marked = Marked()
    lease.instead_refund = {"Status": "won", "Charge": 0}
    assert _refund(marked)["disposition"] == "intent_durable" and _drain(marked) == "pending"
    lease.instead_refund = None
    assert _drain(marked) == "done" and marked.row().finalization_outcome == "refunded"


def _left_by_a_process_that_reads_no_mark(lease: Lease, monkeypatch: pytest.MonkeyPatch, **counts: Any) -> Marked:
    """Such a process accepted the settle before it asked the lease."""
    marked = Marked()
    lease.instead = {"Status": "recorded"}
    read = marked.store.get_gateway_authorization
    with monkeypatch.context() as older:
        older.setattr(marked.store, "get_gateway_authorization",
                      lambda authorization_id: replace(read(authorization_id), lease_mark=None))
        assert marked.settle(**counts)["disposition"] == "intent_durable"
    lease.instead = None
    return marked


@pytest.mark.parametrize("why", ["its row", "its making", "its size"])
def test_the_drain_sends_no_marked_settle_that_has_no_record_to_write_by(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, why: str,
) -> None:
    marked = _left_by_a_process_that_reads_no_mark(lease, monkeypatch)
    asked = len(lease.seen)
    with monkeypatch.context() as broken:
        if why == "its row":
            broken.setattr(fastpath_settle, "_unrecordable", lambda *_args: "generation")
        elif why == "its making":
            broken.setattr(fastpath_settle, "full_record_v1", _raises(ValueError("a request's own words")))
        else:
            broken.setattr(fastpath_settle, "FULL_RECORD_MAX_BYTES", 1)
        assert _drain(marked) == "pending" and len(lease.seen) == asked
    (told,) = [each.getMessage() for each in caplog.records if "no record to write by" in each.getMessage()]
    assert marked.id in told and "own words" not in caplog.text
    assert _drain(marked) == "done"


@pytest.mark.parametrize(("kept", "cost", "why"), [
    ({"reasoning_tokens": 2**63}, None, "values"), ({"elapsed_seconds": 1e16}, None, "values"),
    ({"_trustedrouter_provider_name": "a\ud800"}, None, "values"), ({}, -1, "charge"), ({}, 2**63, "values"),
], ids=ascii)
def test_the_drain_sends_no_marked_settle_whose_values_no_row_can_hold(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kept: dict[str, Any],
    cost: int | None, why: str,
) -> None:
    marked = _left_by_a_process_that_reads_no_mark(lease, monkeypatch)
    asked = len(lease.seen)
    (intent,) = marked.database.settle_outbox.values()
    intent["settle_body"] = json.dumps({**json.loads(intent["settle_body"]), **kept})
    if cost is not None:
        intent["actual_cost_micro"] = cost
    # However old it is, and however often it was tried: it waits for a person.
    intent.update(attempts=7, created_at="2020-01-01T00:00:00Z")
    assert _drain(marked) == "pending" and len(lease.seen) == asked
    (intent,) = marked.database.settle_outbox.values()
    assert intent["attempts"] == 7
    assert f"no record to write by authorization_id={marked.id} why={why}" in caplog.text


@pytest.mark.parametrize("ended", [False, True], ids=["open", "reaped at nothing"])
@pytest.mark.parametrize(("body", "changed"), [
    (None, {"workspace_id": "ws-other"}), (None, {"async_version": 1}), (None, {"model_id": "b/y"}),
    ("{", {"async_version": 1}), ('{"a":%s}' % ("9" * 5000), {"async_version": 1}),
    ("[" * 100_000, {"async_version": 1})],
    ids=["another's", "another wire's", "another model's", "cut short", "a number too long", "nested too deep"])
def test_a_marked_settles_intent_is_held_to_its_row_as_it_is_once_claimed(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, body: str | None, changed: dict[str, Any], ended: bool,
) -> None:
    """What a claim returns was read before it."""
    marked = _left_by_a_process_that_reads_no_mark(lease, monkeypatch)
    if ended:
        _reaped(marked)
    (intent,) = marked.database.settle_outbox.values()
    # Its last attempt, were it spent.
    intent.update(settle_body=body or intent["settle_body"], attempts=7)
    claim = SpannerSettleOutbox._claim_one

    def changed_before_it(outbox: Any, row: Any, **kwargs: Any) -> bool:
        intent.update(changed)
        return claim(outbox, row, **kwargs)

    asked = len(lease.seen)
    with monkeypatch.context() as late:
        late.setattr(SpannerSettleOutbox, "_claim_one", changed_before_it)
        intent["next_attempt_at"] = "2020-01-01T00:00:00Z"
        assert settle_outbox_drain.drain_settle_outbox(10)["outcomes"] == {"candidate_superseded": 1}
    (intent,) = marked.database.settle_outbox.values()
    assert len(lease.seen) == asked and not marked.database.generation_records
    assert (intent["status"], intent["attempts"]) == ("pending", 7)
    # The next worker can have it at once.
    assert (intent["lease_owner"], intent["leased_until"], intent["next_attempt_at"]) == (None, None, "2020-01-01T00:00:00Z")


@pytest.mark.parametrize("since", [{"status": "dead"}, {"status": "done"}, {"lease_owner": "soworker_other"}], ids=str)
def test_a_worker_that_lost_its_claim_asks_no_lease(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, since: dict[str, str],
) -> None:
    """It stalled between the two, and another has the intent, or is done with it."""
    marked = _left_by_a_process_that_reads_no_mark(lease, monkeypatch)
    claim, asked = SpannerSettleOutbox._claim_one, len(lease.seen)

    def stalled_after_it(outbox: Any, row: Any, **kwargs: Any) -> bool:
        claimed = claim(outbox, row, **kwargs)
        (intent,) = marked.database.settle_outbox.values()
        intent.update(since)
        return claimed

    with monkeypatch.context() as late:
        late.setattr(SpannerSettleOutbox, "_claim_one", stalled_after_it)
        assert _drain(marked) == since.get("status", "pending")
    (intent,) = marked.database.settle_outbox.values()
    assert len(lease.seen) == asked and {name: intent[name] for name in since} == since


def test_a_worker_whose_intent_is_gone_asks_no_lease(lease: Lease, monkeypatch: pytest.MonkeyPatch) -> None:
    marked = _left_by_a_process_that_reads_no_mark(lease, monkeypatch)
    claim, asked = SpannerSettleOutbox._claim_one, len(lease.seen)

    def stalled_after_it(outbox: Any, row: Any, **kwargs: Any) -> bool:
        claimed = claim(outbox, row, **kwargs)
        marked.database.settle_outbox.clear()
        return claimed

    with monkeypatch.context() as late:
        late.setattr(SpannerSettleOutbox, "_claim_one", stalled_after_it)
        (intent,) = marked.database.settle_outbox.values()
        intent["next_attempt_at"] = "2020-01-01T00:00:00Z"
        settle_outbox_drain.drain_settle_outbox(10)
    assert len(lease.seen) == asked and not marked.written()


def test_a_settles_intent_left_by_a_process_that_reads_no_mark_is_the_auditors_too(
    lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drain asks with the full record, whatever its own setting, or the auditor
    would have nothing to write."""
    marked = _left_by_a_process_that_reads_no_mark(lease, monkeypatch)
    asked = len(lease.settles())
    assert _drain(marked) == "done"
    (sent,) = lease.settles()[asked:]
    record = json.loads(base64.b64decode(sent["Full"]))
    assert record["v"] == 1 and record["charge"] == sent["Charge"] and sent["Origin"] == "drain"
    assert json.loads(record["authorization"]["payload"])["lease_mark"] == "settle"
    assert not marked.row().settled and not marked.database.generation_records


@pytest.mark.parametrize("changed", [
    {"selected_endpoint_id": "b/y@q/prepaid", "model_id": "b/y"}, {"model_id": "b/y"}, {"selected_usage_type": "BYOK"},
    # One whose provider served the row's model too, which is all its generation says.
    {"selected_endpoint_id": "b/y@openai/prepaid"}, {"selected_endpoint_id": None},
])
@pytest.mark.parametrize("ended", [False, True], ids=["open", "reaped at nothing"])
def test_the_drain_asks_no_lease_of_an_intent_that_its_row_did_not_let_in(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, changed: dict[str, str],
    ended: bool,
) -> None:
    """Nor are a hold's records at no cost made of it."""
    marked = _left_by_a_process_that_reads_no_mark(lease, monkeypatch)
    if ended:
        _reaped(marked)
    (intent,) = marked.database.settle_outbox.values()
    intent.update(changed)
    asked = len(lease.seen)
    assert _drain(marked) == "dead" and len(lease.seen) == asked and not marked.database.generation_records
    assert "names what its row did not let in" in caplog.text


def _reaped(marked: Marked) -> None:
    write_refund(marked.database, marked.id)
    marked.database.gateway_authorizations[marked.id]["zero_reap_at"] = REAPED_AT


OWN, THE_INTENTS = 41, 40


@pytest.mark.parametrize(("changed", "served", "status", "drained"), [
    ({}, THE_INTENTS, "done", "done"),
    # Its drain has given up on it, or will.
    ({"status": "dead"}, OWN, "dead", "dead"), ({"status": "done"}, OWN, "done", "done"),
    ({"status": "dead", "async_version": 1}, OWN, "dead", "dead"),
    ({"status": "done", "async_version": 1}, OWN, "done", "done"),
    ({"selected_endpoint_id": "b/y@q/prepaid", "model_id": "b/y"}, OWN, "pending", "dead"),
    # This drain takes no accepted settle.
    ({"selected_endpoint_id": "b/y@q/prepaid", "model_id": "b/y", "async_version": 1}, OWN, "pending", "pending"),
    # An operator's word that the hold ends so.
    ({"status": "release_approved"}, None, "release_approved", "release_approved"),
    ({"status": "release_approved", "async_version": 1}, None, "release_approved", "release_approved"),
], ids=str)
def test_the_first_settle_after_a_zero_reap_writes_its_records_whatever_an_older_process_left(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any], served: int | None, status: str,
    drained: str,
) -> None:
    marked = _left_by_a_process_that_reads_no_mark(lease, monkeypatch)
    _reaped(marked)
    (intent,) = marked.database.settle_outbox.values()
    intent.update(changed)
    asked = len(lease.seen)
    data = marked.settle(actual_output_tokens=OWN)
    assert (data["already_settled"], data["finalization_outcome"], data["cost_microdollars"]) == (True, "refunded", 0)
    written = [json.loads(each["payload"]) for each in marked.database.generation_records.values()]
    assert [(each["tokens_completion"], each["total_cost_microdollars"]) for each in written] == (
        [(served, 0)] if served else [])
    assert (marked.row().finalized_generation_id is not None) is (served is not None)
    (intent,) = marked.database.settle_outbox.values()
    assert intent["status"] == status and _drain(marked) == drained
    assert len(marked.database.generation_records) == len(written) and len(lease.seen) == asked


@pytest.mark.parametrize("counts", [{"reasoning_tokens": 2**63}, {"elapsed_seconds": 1e16}, {"elapsed_seconds": 1e307}], ids=str)
def test_no_records_at_no_cost_are_made_of_counts_that_no_row_can_hold(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, counts: dict[str, Any],
) -> None:
    """Neither by the drain of the intent that has them, nor by a settle that has none,
    whose hold's records are that intent's, which waits with the attempts that it has."""
    marked = _left_by_a_process_that_reads_no_mark(lease, monkeypatch)
    _reaped(marked)
    (intent,) = marked.database.settle_outbox.values()
    intent["settle_body"], intent["attempts"] = json.dumps({**json.loads(intent["settle_body"]), **counts}), 7
    marked.before, asked = marked.held(), len(lease.seen)
    assert _refused(marked).status_code == 503 and not marked.written()
    for _ in range(2):
        with claim_time_at(dt.datetime(2030, 1, 1, 23, 30, tzinfo=dt.UTC)):
            assert _drain(marked) == "pending" and not marked.database.generation_records
        (intent,) = marked.database.settle_outbox.values()
        assert intent["attempts"] == 7 and _instant(intent["next_attempt_at"]) == _instant("2030-01-01T23:31:00Z")
    assert json.loads(intent["settle_body"]).items() >= counts.items()
    assert marked.row().finalized_generation_id is None and len(lease.seen) == asked
    of_settle, *of_drain = [each.getMessage() for each in caplog.records if each.levelno == logging.ERROR]
    assert of_settle == f"zero-reap settle makes no generation that can be kept authorization_id={marked.id}"
    assert len(of_drain) == 2 and all(
        each.endswith(f"makes no generation that can be kept authorization_id={marked.id}") for each in of_drain)


@pytest.mark.parametrize("changed", [
    {"selected_endpoint_id": "b/y@q/prepaid", "model_id": "b/y"}, {"model_id": "b/y"}, {"selected_usage_type": "BYOK"},
    {"workspace_id": "another"}, {"reservation_id": "another"},
])
def test_the_drain_asks_no_lease_of_a_refund_that_its_row_did_not_let_in(
    lease: Lease, caplog: pytest.LogCaptureFixture, changed: dict[str, str],
) -> None:
    marked = Marked()
    lease.instead_refund = {"Status": "recorded"}
    assert _refund(marked)["disposition"] == "intent_durable"
    (intent,) = marked.database.settle_outbox.values()
    intent.update(changed)
    asked = len(lease.seen)
    assert _drain(marked) == "dead" and len(lease.seen) == asked and not marked.row().settled
    assert "names what its row did not let in" in caplog.text


@pytest.mark.parametrize("status", ["done", "dead"])
def test_an_unmarked_rows_accepted_settle_still_stops_another_after_a_zero_reap(
    lease: Lease, status: str,
) -> None:
    row = Marked(mark=None)
    lease.instead = {"Status": "recorded"}
    assert row.settle()["disposition"] == "intent_durable"
    (intent,) = row.database.settle_outbox.values()
    intent.update(status=status, async_version=1)
    _reaped(row)
    with pytest.raises(HTTPException) as refused:
        row.settle()
    assert refused.value.status_code == 503 and not row.database.generation_records


@pytest.mark.parametrize("changed", [{"selected_endpoint_id": "b/y@openai/prepaid"}, {"workspace_id": "another"}], ids=str)
def test_an_intent_that_changes_as_its_reaped_holds_records_are_written_is_held_to_the_row_again(
    lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, changed: dict[str, str],
) -> None:
    marked = _left_by_a_process_that_reads_no_mark(lease, monkeypatch)
    _reaped(marked)
    record = marked.store.typed_record_zero_reap_settle
    tries = []

    def meanwhile(*args: Any, **kwargs: Any) -> Any:
        tries.append(kwargs)
        (intent,) = marked.database.settle_outbox.values()
        intent.update(changed)
        return record(*args, **kwargs)

    monkeypatch.setattr(marked.store, "typed_record_zero_reap_settle", meanwhile)
    assert _drain(marked) == "dead" and len(tries) == 1 and not marked.database.generation_records
    assert "names what its row did not let in" in caplog.text


def test_the_reaper_leaves_a_marked_rows_settle_to_the_auditor(
    lease: Lease, caplog: pytest.LogCaptureFixture,
) -> None:
    marked = Marked()
    marked.settle()
    lease.winner = {"Status": "settled", "Outcome": "settled", "Cost": 306, "CostKnown": True}
    caplog.clear()
    told = fastpath_settle.reconcile_reaped(
        gateway._fastpath_client, marked.store, marked.id, now=dt.datetime(2100, 1, 1, tzinfo=dt.UTC), grace_seconds=1)
    # It asks again later, and writes no record.
    assert told == fastpath_settle.RECONCILED_PENDING
    assert not marked.row().settled and not marked.database.generation_records
    assert "settled_without_intent" not in caplog.text


def test_the_drain_writes_a_marked_rows_refund(lease: Lease) -> None:
    marked = Marked()
    lease.instead_refund = {"Status": "recorded"}
    assert _refund(marked)["disposition"] == "intent_durable"
    lease.instead_refund = None
    assert _drain(marked) == "done"
    assert marked.row().settled and marked.row().finalization_outcome == "refunded"


@pytest.mark.parametrize(("answer", "want_outcome", "want_cost"), [
    ({"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True}, "refunded", 0),
    ({"Status": "won", "Kind": "release", "Charge": 0}, "refunded", 0),
    (
        {
            "Status": "won", "Kind": "reap", "Charge": 77, "SnapshotSeq": 3,
            "Snapshot": {"counts": USAGE, "endpoint": None, "charge": 77},
        },
        "reaped_snapshot", 77,
    ),
    (
        {
            "Status": "settled", "Outcome": "reaped_snapshot", "Cost": 77, "CostKnown": True, "SnapshotSeq": 3,
            "Snapshot": {"counts": USAGE, "endpoint": None, "charge": 77},
        },
        "reaped_snapshot", 77,
    ),
], ids=["closed_refund", "won_release", "won_reap", "closed_reap"])
def test_the_drain_writes_a_marked_rows_refund_decision(
    lease: Lease, answer: dict[str, Any], want_outcome: str, want_cost: int,
) -> None:
    """The drain finishes a marked refund intent for each decided non-settle answer."""
    marked = Marked()
    lease.instead_refund = {"Status": "recorded"}
    assert _refund(marked)["disposition"] == "intent_durable"
    decided = copy.deepcopy(answer)
    if "Snapshot" in decided:
        decided["Snapshot"]["endpoint"] = marked.authorized["endpoint_id"]
    lease.instead_refund = decided
    assert _drain(marked) == "done"
    row = marked.row()
    assert row.settled and row.finalization_outcome == want_outcome
    assert row.finalized_cost_microdollars == want_cost


@pytest.mark.parametrize(("disposition", "want_outcome", "want_finalization", "want_cost", "zero_reap"), [
    (
        {"Status": "settled", "Outcome": "refunded", "Cost": 0, "CostKnown": True},
        fastpath_settle.RECONCILED_REFUND, "refunded", 0, False,
    ),
    (
        {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0},
        fastpath_settle.RECONCILED_REFUND, "refunded", 0, True,
    ),
    (
        {
            "Status": "settled", "Outcome": "reaped_snapshot", "Cost": 77, "CostKnown": True, "SnapshotSeq": 3,
            "Snapshot": {"counts": USAGE, "endpoint": None, "charge": 77},
        },
        fastpath_settle.RECONCILED_REAP, "reaped_snapshot", 77, False,
    ),
], ids=["refunded", "zero_reap", "reaped_snapshot"])
def test_the_reaper_records_a_marked_rows_ended_disposition(
    lease: Lease, disposition: dict[str, Any], want_outcome: str, want_finalization: str, want_cost: int,
    zero_reap: bool,
) -> None:
    """The reaper records a marked row for each ended lease disposition."""
    marked = Marked()
    answer = copy.deepcopy(disposition)
    if "Snapshot" in answer:
        answer["Snapshot"]["endpoint"] = marked.authorized["endpoint_id"]
    lease.winner = answer
    told = fastpath_settle.reconcile_reaped(
        gateway._fastpath_client, marked.store, marked.id, now=dt.datetime(2100, 1, 1, tzinfo=dt.UTC), grace_seconds=1)
    row = marked.row()
    assert told == want_outcome
    assert row.settled and row.finalization_outcome == want_finalization
    assert row.finalized_cost_microdollars == want_cost
    assert (row.zero_reap_at is not None) is zero_reap


def _seed_leased_not_streaming(marked: Marked, *, mark: str | None = "settle") -> None:
    row = marked.database.gateway_authorizations[marked.id]
    payload = json.loads(row["payload"])
    payload["stage_d_reason"] = NOT_STREAMING_SNAPSHOT_REASON
    if mark is None:
        payload.pop("lease_mark", None)
    else:
        payload["lease_mark"] = mark
    row["lease_mark"] = mark
    row["payload"] = json_body(payload)
    marked.before = marked.held()


def test_not_admitted_so_takes_leased_not_streaming_with_settle_mark_only(lease: Lease) -> None:
    row = replace(Marked().row(), stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON)
    assert not_admitted_so(row) == []
    assert not_admitted_so(replace(row, lease_mark=None)) == []
    assert not_admitted_so(replace(row, pricing_snapshot=None)) == ["pricing_snapshot"]
    assert not_admitted_so(replace(row, receipt_fee_basis_points=1200)) == ["pricing_snapshot"]
    assert not_admitted_so(replace(row, lease_mark=fastpath_marks.SETTLES_AND_HEARTBEATS)) == ["lease_mark"]

    marked = Marked()
    _seed_leased_not_streaming(marked, mark=fastpath_marks.SETTLES_AND_HEARTBEATS)
    with marked.database.snapshot() as reader, pytest.raises(AuthorizationDataError, match="lease_mark"):
        read_gateway_authorization(reader, param_types, marked.id)


def test_leased_not_streaming_marked_older_wire_settle_and_refund(
    lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    marked = Marked()
    _seed_leased_not_streaming(marked, mark="settle")
    endpoint_id = marked.authorized["endpoint_id"]
    # Reprice the endpoint in the live catalog to confirm settle uses frozen
    # prices: its headline prices, and the tiers that a charge is made of.
    live = catalog.MODEL_ENDPOINTS[endpoint_id]
    prompt, completion = "prompt_price_microdollars_per_million_tokens", "completion_price_microdollars_per_million_tokens"
    expected_frozen = (90 * getattr(live, prompt) + 40 * getattr(live, completion) + 500_000) // 1_000_000

    def dearer(priced: Any) -> Any:
        return replace(priced, **{name: getattr(priced, name) * 10 for name in (prompt, completion)})

    repriced = replace(dearer(live), price_tiers=tuple(dearer(tier) for tier in live.price_tiers))
    monkeypatch.setitem(catalog.MODEL_ENDPOINTS, endpoint_id, repriced)

    def charge_of(endpoint: Any) -> int:
        (candidate,) = endpoint_pricing_document([endpoint])["candidates"]
        return endpoint_cost_microdollars_from_candidate(candidate, 90, 40)

    assert charge_of(live) == expected_frozen < charge_of(repriced)

    data = marked.settle(streamed=False)
    (sent,) = lease.settles()
    assert data["disposition"] == "finalized" and data["finalization_outcome"] == "settled"
    assert sent["Charge"] == data["cost_microdollars"] == expected_frozen
    assert not marked.written()
    record = json.loads(base64.b64decode(sent["Full"]))
    assert record["v"] == 1
    assert json.loads(record["authorization"]["payload"])["stage_d_reason"] == NOT_STREAMING_SNAPSHOT_REASON
    assert json.loads(record["authorization"]["payload"])["lease_mark"] == "settle"
    assert json.loads(record["generation"]["payload"])["streamed"] is False
    assert json.loads(record["activity"]["payload"])["streamed"] is False
    assert json.loads(record["benchmark"]["payload"])["streamed"] is False
    assert sent["Charge"] == data["cost_microdollars"]

    marked.write_winner(sent)
    again = marked.settle(streamed=False)
    assert again["already_settled"] is True and again["cost_microdollars"] == data["cost_microdollars"]

    lease.winner = None
    refund_marked = Marked()
    _seed_leased_not_streaming(refund_marked, mark="settle")
    refund_data = _refund(refund_marked)
    assert refund_data["disposition"] == "already_finalized" and refund_data["finalization_outcome"] == "refunded"
    assert refund_marked.row().settled and refund_marked.row().finalized_cost_microdollars == 0


@pytest.mark.parametrize(("how", "answer", "zero_reap"), [
    ("by_owner_release_on_settle", {"Status": "won", "Kind": "release", "Charge": 0}, False),
    ("by_owner_released_disposition", {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True}, False),
    (
        "after_owner_gone_zero_reap",
        {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0},
        True,
    ),
])
def test_leased_not_streaming_marked_hold_ends_uncharged(
    lease: Lease, how: str, answer: dict[str, Any], zero_reap: bool,
) -> None:
    marked = Marked()
    _seed_leased_not_streaming(marked, mark="settle")
    assert marked.row().pricing_snapshot is not None
    if how == "by_owner_release_on_settle":
        lease.instead = answer
        data = marked.settle(streamed=False)
        assert (data["already_settled"], data["finalization_outcome"], data["cost_microdollars"]) == (
            True, "refunded", 0,
        )
    else:
        lease.winner = answer
        outcome = fastpath_settle.reconcile_reaped(
            gateway._fastpath_client,
            marked.store,
            marked.id,
            now=dt.datetime(2100, 1, 1, tzinfo=dt.UTC),
            grace_seconds=1,
        )
        assert outcome == fastpath_settle.RECONCILED_REFUND
    row = marked.row()
    assert row.settled and row.finalization_outcome == "refunded"
    assert row.finalized_cost_microdollars == 0
    assert row.finalized_generation_id is None
    assert (row.zero_reap_at is not None) is zero_reap
    assert not marked.database.generation_records
