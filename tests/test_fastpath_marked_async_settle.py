"""A marked row's settle on async-v1 and in `sync` mode (docs/design/
fast-admission-terminals.md, section 4.2): the checks of a fresh settle, then the
lease's decision in the shape the gateway takes from each mode, or a retry."""

from __future__ import annotations

import base64
import copy
import dataclasses
import datetime as dt
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from google.api_core.exceptions import ServiceUnavailable

from tests.test_async_settle_handler import NOW, _drain_async, _env_context, call, prepare
from tests.test_async_settle_memory import Clock as MemoryClock
from tests.test_async_settle_memory import ParkedThread
from tests.test_fastpath_marked_settle import (
    DOOR,
    LEASE_ID,
    Lease,
    beaten,
    write_refund,
    write_winner,
)
from tests.test_settle_outbox_drain import _client
from trusted_router import billing_snapshot as billing
from trusted_router.async_settle_ticket import verify_lookup_ticket
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import (
    async_settle_memory,
    fastpath_marked,
    fastpath_settle,
    leased_wire,
    refill_followups,
    settle_followups,
)
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.stage_d import (
    MESSAGES_SNAPSHOT_REASON,
    NOT_STREAMING_SNAPSHOT_REASON,
    canonical_pricing_snapshot,
    endpoint_pricing_document,
)
from trusted_router.storage_gcp_analytics_outbox import SpannerAnalyticsOutbox
from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
from trusted_router.storage_models import GatewayAuthorization

# What the gateway's own tests hold it to take, as the design's table has it.
ANSWERS = json.loads((Path(__file__).parent / "fixtures/marked_settle_answers.json").read_text())
MODEL, ENDPOINT = "openai/billing-v1", "openai/billing-v1@openai/prepaid"
PRICES = ModelEndpoint(
    id=ENDPOINT, model_id=MODEL, provider="openai", usage_type="Credits",
    prompt_price_microdollars_per_million_tokens=500_000,
    completion_price_microdollars_per_million_tokens=500_000)
# One input token and one output token cost two microdollars, and the other
# body's three and two cost three.
OTHER_USAGE = {"input_tokens": 3, "output_tokens": 2, "cache_read_tokens": 0, "cache_creation_tokens": 0,
               "reasoning_tokens": 0}
COUNTS = {"input_tokens": 1, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
          "price_tier_input_tokens": 0, "reasoning_tokens": 0}


class Held:
    """One marked hold with a live ticket, and all that its store holds."""

    def __init__(
        self, env: Any, kind: str = "settle", *, streamed: bool = True, route_type: str = "chat.completions",
        **authorize: Any,
    ) -> None:
        self.env = env
        self.store, self.database, self.runtime, self.settings = env
        self.database.fastpath_leases[LEASE_ID] = {
            "workspace_id": "ws-v1", "state": "open", "retire_at": None, "admit_floor": None}
        for name, value in {
            "fastpath_full_record": True, "fastpath_marked_settles": True, "fastpath_pilot_workspaces": "ws-v1",
            "async_settle_fastpath_overlap_workspaces": "ws-v1",
        }.items():
            setattr(self.settings, name, value)
        self.settings.parse_fastpath_pilot()
        self.settings.parse_fastpath_overlap_workspaces()
        self.sent, self.authorization, key = prepare(env, kind=kind, authorize={
            "authorization_id": "auth-v1", "fastpath_envelope": "sealed-marked", "stage_d_boot_kid": "boot-marked",
            "fastpath_end_of_life": "2099-01-01T00:00:00Z", "fastpath_lease_id": LEASE_ID,
            "fastpath_mark": lambda _row: "settle", "stage_d_reason": "ok", "invocation_nonce": "nonce-v1",
            "idempotency_key": "held", "idempotency_fingerprint": "f" * 64,
            "stage_d_prompt_tokens": 8, "stage_d_max_output_tokens": 16,
            "pricing_snapshot": canonical_pricing_snapshot(endpoint_pricing_document([PRICES])), **authorize},
            context={"streamed": streamed, "route_type": route_type})
        self.key = str(key.hash)
        self.other = copy.deepcopy(self.sent)
        self.other["raw_usage"] = dict(OTHER_USAGE)
        usage = self.other["terminal"]["usage"]
        usage.update(uncached_input_tokens=3, total_prompt_tokens=3, output_tokens=2)
        self.other["terminal"]["charge_micro"] = 3 if kind == "settle" else 0
        self.before = self.held()

    def row(self) -> GatewayAuthorization:
        row = self.store.get_gateway_authorization("auth-v1")
        assert row is not None
        return row

    def held(self) -> str:
        return json.dumps([
            self.database.gateway_authorizations, self.database.reservations, self.database.settle_outbox,
            self.database.generation_records,
            {str(key): row for key, row in self.database.typed[KEY_LIMIT_TABLE].items()},
        ], default=str, sort_keys=True)

    def written(self) -> bool:
        return self.held() != self.before

    def hand_off(self, mode: str) -> dict[Any, Any]:
        """Have async-v1 keep its settles as `mode` does, and what it keeps them in."""
        self.settings.async_settle_handoff_mode = mode
        if mode == "outbox":
            return self.database.settle_outbox
        self.runtime.memory = async_settle_memory.MemoryHandoff(clock=MemoryClock())
        self.runtime.memory.thread = ParkedThread()
        return self.runtime.memory.index

    def reads(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """Every read of an authorization from here on."""
        read, typed, seen = self.store.get_gateway_authorization, SpannerSettleOutbox.authorization, []

        def noted(authorization_id: str) -> Any:
            seen.append(authorization_id)
            return read(authorization_id)

        def typed_noted(outbox: SpannerSettleOutbox, authorization_id: str) -> Any:
            seen.append(authorization_id)
            return typed(outbox, authorization_id)

        monkeypatch.setattr(self.store, "get_gateway_authorization", noted)
        monkeypatch.setattr(SpannerSettleOutbox, "authorization", typed_noted)
        return seen

    def ask(self, mode: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        """The answer's status and body, as each leaves the route."""
        try:
            answer = call(self.env, body or self.sent, synchronous=mode == "sync")
        except HTTPException as refused:
            return refused.status_code, _without_source(refused.detail)
        return answer.status_code, json.loads(answer.body)

    def older(self, **changes: Any) -> dict[str, Any]:
        """The same settle by the older wire's body, as the gateway's copy has it."""
        body = GatewaySettleRequest(**{
            "authorization_id": "auth-v1", "actual_input_tokens": 1, "actual_output_tokens": 1,
            "selected_endpoint": ENDPOINT, "status": "success", "route_type": "chat.completions", "streamed": True,
            **changes})
        return gateway._settle_gateway_authorization(body, success=True, settings=self.settings)["data"]


def _without_source(detail: Any) -> dict[str, Any]:
    return {"error": {name: str(value.value) if hasattr(value, "value") else value
                      for name, value in detail["error"].items()}}


def _golden(mode: str, name: str, row: str = "") -> tuple[int, Any]:
    """The one answer of that name, or the table row's if two have it."""
    (entry,) = [each for each in ANSWERS if (each["mode"], each["name"]) == (mode, name) and row in ("", each["row"])]
    status, body = entry["status"], copy.deepcopy(entry["body"])
    data = body.get("data", {})
    if "finalization_outcome" in data and data["finalization_outcome"] != "refunded":
        # The generator's authorization has no region.
        data["region"] = "us-central1"
    return status, body


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    with _env_context(monkeypatch) as built:
        yield built


@pytest.fixture
def lease(monkeypatch: pytest.MonkeyPatch) -> Iterator[Lease]:
    lease, noted = Lease(), []
    monkeypatch.setattr(gateway, "_fastpath_client", fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0,
        transport=httpx.MockTransport(lease.handle)))

    def note(*args: Any, **_kwargs: Any) -> None:
        noted.append(args)

    monkeypatch.setattr(refill_followups.FOLLOW_UPS, "note", note)
    monkeypatch.setattr(settle_followups.SETTLE_FOLLOW_UPS, "note", note)
    yield lease
    # Not raised where it is noted, since nothing a note raises is the answer's.
    assert not noted, "the auditor's records bring what follows a marked settle"


MODES = ("async_v1", "sync")


def _won(held: Held, mode: str) -> tuple[int, Any]:
    """The answer to the settle that `held` sends, once it has won."""
    status, body = _golden(mode, "settled" if mode == "sync" else "settled_duplicate")
    if mode == "async_v1":
        # The generator's key has another hash.
        body["data"]["acceptance"]["payload_hash"] = billing.canonical_hash(
            handler.parse(json.dumps(held.sent).encode()).terminal)
    return status, body


@pytest.mark.parametrize("handoff", ["outbox", "memory"])
@pytest.mark.parametrize("mode", MODES)
def test_a_settle_that_won_is_finished_and_writes_nothing(env: Any, lease: Lease, mode: str, handoff: str) -> None:
    held = Held(env)
    kept = held.hand_off(handoff)
    for _ in range(2):
        assert held.ask(mode) == _won(held, mode)
    assert not held.written() and not kept
    one, two = lease.settles()
    assert one == two and one["Origin"] == mode and one["Charge"] == 2


@pytest.mark.parametrize("wires", [("async_v1", "sync"), ("sync", "async_v1")])
def test_a_retry_in_the_other_mode_is_the_same_settle(env: Any, lease: Lease, wires: tuple[str, str]) -> None:
    held = Held(env)
    assert [held.ask(mode)[0] for mode in wires] == [200, 200]
    one, two = lease.settles()
    assert one["Full"] == two["Full"] and not held.written()


def test_decided_retry_other_body_async_v1_409_then_sync_final(env: Any, lease: Lease) -> None:
    """Body A won and its reply was lost. Until A's record is on the row, body B
    is told to try again. Then `async-v1` sends it to `sync` mode at once, which
    tells it A's facts."""
    held = Held(env)
    assert held.ask("async_v1")[0] == 200
    assert held.ask("async_v1", held.other) == _golden("async_v1", "sync_required")
    assert held.ask("sync", held.other) == _golden("sync", "unavailable")
    assert not held.written()
    write_winner(held.database, "auth-v1", lease.settles()[0])
    asked = len(lease.seen)
    for body in (held.other, held.sent):
        assert held.ask("async_v1", body) == _golden("async_v1", "conflict")
        status, told = held.ask("sync", body)
        assert status == 200 and told["data"]["already_settled"] is True
        assert (told["data"]["cost_microdollars"], told["data"]["finalization_outcome"]) == (2, "settled")
    # The row answers, and the lease is asked no more.
    assert len(lease.seen) == asked


SAID = {"v": 1, "app": "Example App", "finish_reason": "length", "elapsed_ms": 1_234}


@pytest.mark.parametrize("again", [
    {**SAID, "app": "Another App"}, {**SAID, "elapsed_ms": 1_235}, None,
], ids=["another_app", "another_time", "nothing"])
def test_a_marked_settle_that_says_something_else_waits_for_the_firsts_record(
    env: Any, lease: Lease, again: dict[str, Any] | None,
) -> None:
    """The lease knows its winner by the whole record, and the record holds what
    the settle said of its request. So the same settle with other words is told to
    come again until the first one's record is on the row, and then has its facts.
    Nothing is charged twice, and the first one's words stay."""
    held = Held(env)
    first = {**held.sent, "activity": SAID}
    other = {**held.sent, "activity": again} if again is not None else held.sent
    for _ in range(2):  # The gateway sends the same bytes on every try.
        assert held.ask("async_v1", first) == _won(held, "async_v1")
    assert held.ask("async_v1", other) == _golden("async_v1", "sync_required")
    assert held.ask("sync", other) == _golden("sync", "unavailable")
    assert not held.written()

    write_winner(held.database, "auth-v1", lease.settles()[0])
    written = held.held()
    status, told = held.ask("sync", other)
    assert status == 200 and told["data"]["already_settled"] is True
    assert (told["data"]["cost_microdollars"], told["data"]["finalization_outcome"]) == (2, "settled")
    assert held.held() == written
    (record,) = held.database.generation_records.values()
    kept = json.loads(record["payload"])
    assert (kept["app"], kept["elapsed_milliseconds"]) == ("Example App", 1_234)


UNDECIDED = {
    "drain_log": {"Status": "recorded"}, "failed": {"Status": "failed"},
    "closed_lease_with_no_outcome": {"Status": "settled", "Outcome": "pending"}, "no_answer": None,
    "a_win_that_tells_no_record": {"Status": "won", "Kind": "settle", "Charge": 2},
}


@pytest.mark.parametrize("handoff", ["outbox", "memory"])
@pytest.mark.parametrize("answer", UNDECIDED.values(), ids=UNDECIDED)
def test_marked_async_v1_settle_without_decision_answers_sync_required(
    env: Any, lease: Lease, answer: dict[str, Any] | None, handoff: str,
) -> None:
    held = Held(env)
    kept = held.hand_off(handoff)
    lease.instead, lease.down = answer, answer is None
    assert held.ask("async_v1") == _golden("async_v1", "sync_required")
    assert held.ask("sync") == _golden("sync", "unavailable")
    assert not held.written() and not kept
    lease.instead, lease.down = None, False
    assert held.ask("sync") == _golden("sync", "settled")


def test_an_expired_tickets_marked_settle_is_answered_sync_required_and_then_finished(env: Any, lease: Lease) -> None:
    """In `sync` mode, with the same ticket, however long it has run out."""
    held = Held(env)
    with pytest.MonkeyPatch.context() as later:
        later.setattr(handler.time, "time", lambda: 1791245101, raising=False)
        status, body = held.ask("async_v1")
        assert status == 200 and body["data"]["acceptance"]["status"] == "sync_required"
        assert body["data"]["reason"] == "ticket_expired" and not lease.settles() and not held.written()
        assert held.ask("sync") == _golden("sync", "settled") and len(lease.settles()) == 1


ENDED = {
    "refunded": ({"Status": "won", "Kind": "refund", "Charge": 0}, "refunded"),
    "released": ({"Status": "won", "Kind": "release", "Charge": 0}, "released"),
    "closed_released": ({"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True}, "released"),
    "reaped_snapshot": ({"Status": "won", "Kind": "reap", "Charge": 1, "SnapshotSeq": 3, "Snapshot": {
        "counts": COUNTS, "endpoint": ENDPOINT, "charge": 1}}, "reaped_snapshot"),
}


@pytest.mark.parametrize("answer,name", ENDED.values(), ids=ENDED)
@pytest.mark.parametrize("first", MODES)
def test_a_hold_that_ended_otherwise_is_recorded_and_told(
    env: Any, lease: Lease, first: str, answer: dict[str, Any], name: str,
) -> None:
    held = Held(env)
    if name == "reaped_snapshot":
        beaten(held.database.gateway_authorizations["auth-v1"], ENDPOINT, COUNTS)
    lease.instead = answer
    assert held.ask(first) == _golden(first, "conflict" if first == "async_v1" else name)
    row = held.row()
    assert row.settled and row.finalization_outcome == ("reaped_snapshot" if name == "reaped_snapshot" else "refunded")
    assert held.database.gateway_authorizations["auth-v1"]["terminal_at"] is not None
    assert not held.database.settle_outbox
    assert held.ask("async_v1") == _golden("async_v1", "conflict")
    assert held.ask("sync") == _golden("sync", name)
    assert len(lease.settles()) == 1


@pytest.mark.parametrize("answer,asked", [
    ({"Status": "won", "Kind": "refund", "Charge": 0}, 0),
    ({"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0}, 2),
], ids=["refunded", "reaped at nothing"])
def test_the_zero_cost_records_of_a_hold_reaped_at_nothing_are_asked_for_until_written(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], asked: int,
) -> None:
    """The first try settles the row and fails at the records, the second writes
    them, and the third, as every retry of any other settled row, asks for none."""
    held, calls = Held(env), 0
    held.store.generation_store._analytics_outbox = SpannerAnalyticsOutbox(held.database, held.store._param_types)
    lease.instead = answer
    record = type(held.store).typed_record_zero_reap_settle

    def failing_once(store: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ServiceUnavailable("down")
        return record(store, *args, **kwargs)

    monkeypatch.setattr(type(held.store), "typed_record_zero_reap_settle", failing_once)
    first = held.ask("async_v1")
    assert held.row().settled and not held.database.generation_records
    assert first == _golden("async_v1", "sync_required" if asked else "conflict")
    assert held.ask("async_v1") == held.ask("async_v1") == _golden("async_v1", "conflict")
    assert calls == asked and len(held.database.generation_records) == (1 if asked else 0)


def test_a_settle_that_is_not_fresh_is_refused_as_today_and_never_asked_of_the_lease(env: Any, lease: Lease) -> None:
    held = Held(env)
    settings, runtime = held.settings, held.runtime

    def refused(reason: str) -> None:
        status, body = held.ask("async_v1")
        assert status == 200 and body["data"]["reason"] == reason
        assert body["data"]["acceptance"]["status"] == "sync_required"

    settings.async_settle_enabled = False
    with pytest.MonkeyPatch.context() as unread:
        # Nor is its row asked for.
        seen = held.reads(unread)
        refused("disabled")
        assert not seen
    settings.async_settle_enabled = True
    with pytest.MonkeyPatch.context() as later:
        later.setattr(handler.time, "time", lambda: 1791245101, raising=False)
        refused("ticket_expired")
    epoch, runtime.epoch = runtime.epoch, runtime.epoch + 1
    assert held.ask("async_v1") == _golden("async_v1", "unauthorized", "ticket_refused_epoch_or_region")
    runtime.epoch = epoch
    settings.async_settle_fastpath_overlap_workspaces = ""
    settings.parse_fastpath_overlap_workspaces()
    refused("not_eligible")
    assert not lease.settles() and not held.written()
    # `sync` mode asks the lease whatever any of them says.
    settings.async_settle_enabled = False
    runtime.epoch += 1
    assert held.ask("sync") == _golden("sync", "settled")


@pytest.mark.parametrize(("answer", "counted"), [
    (None, "settle wire=async-v1"),
    ({"Status": "settled", "Outcome": "settled", "Cost": 2, "CostKnown": True}, "settle_already_decided wire=async-v1"),
], ids=["open", "closed"])
def test_a_settle_that_won_is_counted_by_its_wire(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | None, counted: str,
) -> None:
    held, counts = Held(env), []
    monkeypatch.setattr(leased_wire.shape_counts.LEASED, "add", counts.append)
    if answer is not None:
        held.ask("async_v1")
        (sent,) = lease.settles()
        answer["Digest"] = base64.b64encode(hashlib.sha256(base64.b64decode(sent["Full"])).digest()).decode()
        counts.clear()
    lease.instead = answer
    assert held.ask("async_v1")[0] == 200
    assert [each.partition(" age=")[0] for each in counts] == [counted]


def test_what_protects_an_intent_does_not_hold_a_marked_settle_back(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env[2].admission.health = None
    held = Held(env)
    ticket = verify_lookup_ticket(held.sent["settlement_ticket"], [held.runtime.signer.trusted], NOW)
    assert not ticket.async_eligible
    monkeypatch.setattr(type(held.settings), "async_settle_accept_region_allowed", lambda _self: False)
    held.settings.service_surface = "internal"
    assert held.ask("async_v1")[0] == 200 and held.ask("sync") == _golden("sync", "settled")
    assert len(lease.settles()) == 2


@pytest.mark.parametrize("handoff", ["outbox", "memory"])
def test_a_marked_rows_refund_is_kept_by_no_process(
    env: Any, lease: Lease, caplog: pytest.LogCaptureFixture, handoff: str,
) -> None:
    held = Held(env, kind="refund")
    kept = held.hand_off(handoff)
    status, body = held.ask("async_v1")
    assert status == 200 and body["data"]["acceptance"]["status"] == "sync_required"
    assert not lease.seen and not held.written() and not kept
    # It is not taken for a settle that the lease left undecided.
    assert "marked settle undecided" not in caplog.text
    status, body = held.ask("sync")
    assert status == 200 and body["data"]["trusted_router_settlement"]["settlement_status"] == "refunded"
    assert [path for path, _sent in lease.seen] == ["/v1/refund"]
    assert held.row().finalization_outcome == "refunded"


def test_a_marked_rows_refund_waits_for_the_settle_that_won(env: Any, lease: Lease) -> None:
    held = Held(env, kind="refund")
    lease.instead_refund = {"Status": "won", "Kind": "settle", "Charge": 2}
    assert held.ask("sync") == _golden("sync", "unavailable")
    assert not held.row().settled and not held.database.generation_records


@pytest.mark.parametrize("handoff", ["outbox", "memory"])
@pytest.mark.parametrize(("marked_settles", "mark"), [(False, "settle"), (True, None)], ids=["off", "unmarked"])
def test_an_async_settle_is_kept_as_it_was(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, handoff: str, marked_settles: bool, mark: str | None,
) -> None:
    """With the setting off, and for a row that has no mark. Only the setting has it
    read the row."""
    held = Held(env, fastpath_mark=lambda _row: mark)
    held.settings.fastpath_marked_settles = marked_settles
    kept, seen = held.hand_off(handoff), held.reads(monkeypatch)
    for module in (refill_followups.FOLLOW_UPS, settle_followups.SETTLE_FOLLOW_UPS):
        monkeypatch.setattr(module, "note", lambda *_args, **_kwargs: None)
    status, body = held.ask("async_v1")
    assert status == 202 and body["data"]["acceptance"]["status"] == "accepted"
    assert len(kept) == 1 and not lease.seen and len(seen) == int(marked_settles)


@pytest.mark.parametrize(("kind", "marked_settles", "reads"), [
    ("refund", False, 2), ("refund", True, 3), ("settle", False, 2), ("settle", True, 3),
])
def test_sync_mode_reads_the_row_once_more_for_its_mark(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, kind: str, marked_settles: bool, reads: int,
) -> None:
    held = Held(env, kind=kind, fastpath_mark=lambda _row: None)
    held.settings.fastpath_marked_settles = marked_settles
    for module in (refill_followups.FOLLOW_UPS, settle_followups.SETTLE_FOLLOW_UPS):
        monkeypatch.setattr(module, "note", lambda *_args, **_kwargs: None)
    seen = held.reads(monkeypatch)
    assert held.ask("sync")[0] == 200 and len(seen) == reads


@pytest.mark.parametrize(("field", "value"), [
    ("workspace_id", "another"), ("key_hash", "another"), ("credit_reservation_id", "another"),
    ("invocation_nonce", "another"), ("invocation_nonce", None),
    ("candidate_endpoint_ids", ["openai/billing-v1@other/prepaid"]), ("candidate_endpoint_ids", []),
    ("candidate_model_ids", ["openai/other"]), ("candidate_model_ids", []),
    # Both are among what the row names, and not side by side.
    ("candidate_model_ids", ["openai/other", ENDPOINT.rpartition("@")[0]]),
])
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", ["settle", "refund"])
def test_a_ticket_that_differs_from_its_row_is_refused(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str, kind: str, field: str, value: Any,
) -> None:
    """It agrees with its terminal, and its key signed it. The auditor would refuse
    the record, which the lease would have charged by then."""
    held = Held(env, kind=kind)
    row = dataclasses.replace(held.row(), **{field: value})
    monkeypatch.setattr(held.store, "get_gateway_authorization", lambda _id: row)
    assert held.ask(mode) == _golden(mode, "unauthorized", "ticket_refused_signature_or_binding")
    assert not lease.seen and not held.written()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("found", ["nothing", "no answer", "one that does not hold together", "half of one"])
def test_a_row_that_cannot_be_read_is_a_retry(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str, found: str,
) -> None:
    """Never taken for an unmarked one, whose settle memory alone would hold, nor
    for the ticket's fault."""
    held = Held(env)
    kept = held.hand_off("memory")
    if found in {"one that does not hold together", "half of one"}:
        stored = held.database.gateway_authorizations["auth-v1"]
        if found == "half of one":
            stored["payload"] = stored["payload"][:100]
        else:
            stored["reservation_id"] = "another"
        assert held.ask(mode) == _golden("sync", "unavailable") and not lease.seen and not kept
        return

    def read(_id: str) -> None:
        if found == "no answer":
            raise ServiceUnavailable("down")

    monkeypatch.setattr(held.store, "get_gateway_authorization", read)
    assert held.ask(mode) == _golden("sync", "unavailable")
    assert not lease.seen and not kept


@pytest.mark.parametrize("mode", MODES)
def test_a_record_that_cannot_be_made_is_not_the_tickets_fault(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    held = Held(env)
    kept = held.hand_off("memory")

    def broken(*_args: Any, **_kwargs: Any) -> bytes:
        raise ValueError("no record")

    monkeypatch.setattr(fastpath_settle, "full_record_v1", broken)
    assert held.ask(mode) == _golden(mode, "sync_required" if mode == "async_v1" else "unavailable")
    assert not lease.seen and not kept and not held.written()


def _intent_of_an_older_process(held: Held) -> None:
    """One that reads no mark accepts the settle, and stops before it is decided."""
    held.settings.fastpath_marked_settles = False
    with pytest.MonkeyPatch.context() as older:
        # What follows such a settle is its own to note.
        for note in ("note_refill", "note_followups"):
            older.setattr(handler, note, lambda *_args: None)
        status, body = held.ask("async_v1")
    assert status == 202 and body["data"]["acceptance"]["status"] == "accepted"
    held.settings.fastpath_marked_settles = True


@pytest.mark.parametrize("body", ["the same", "another"])
@pytest.mark.parametrize("admission", [True, False])
def test_an_older_processs_intent_says_nothing_of_what_the_lease_decided(
    env: Any, lease: Lease, body: str, admission: bool,
) -> None:
    """Its answer would be a pending one at the cost that it proposed, which the
    gateway takes as final."""
    held = Held(env)
    _intent_of_an_older_process(held)
    sent = held.other if body == "the same" else held.sent
    assert held.ask("sync", sent)[0] == 200
    (won,) = lease.settles()
    again = held.sent if body == "another" else held.other
    other = held.other if body == "another" else held.sent
    held.settings.async_settle_enabled = admission
    # The winner is not written yet: its own body is told of it, and no other.
    status, told = held.ask("async_v1", other)
    assert status == 200 and told["data"]["acceptance"]["status"] == "sync_required"
    assert held.ask("sync", other) == _golden("sync", "unavailable")
    assert held.ask("sync", again)[1]["data"]["cost_microdollars"] == won["Charge"]
    write_winner(held.database, "auth-v1", won)
    for each in (again, other):
        assert held.ask("sync", each)[1]["data"]["cost_microdollars"] == won["Charge"]


def test_an_accepted_settles_records_at_no_cost_are_its_drains(env: Any, lease: Lease) -> None:
    """An older process accepted it, and its hold was reaped at nothing since."""
    held = Held(env)
    held.store.generation_store._analytics_outbox = SpannerAnalyticsOutbox(held.database, held.store._param_types)
    _intent_of_an_older_process(held)
    write_refund(held.database, "auth-v1")
    held.database.gateway_authorizations["auth-v1"]["zero_reap_at"] = dt.datetime(2026, 10, 1, tzinfo=dt.UTC)
    with pytest.raises(HTTPException) as refused:
        held.older()
    assert refused.value.status_code == 503 and not held.database.generation_records
    with pytest.MonkeyPatch.context() as draining:
        # Its check of the balance, as after any accepted settle.
        draining.setattr(refill_followups.FOLLOW_UPS, "note", lambda *_args, **_kwargs: None)
        _drain_async()
    (intent,) = held.database.settle_outbox.values()
    (written,) = [json.loads(each["payload"]) for each in held.database.generation_records.values()]
    assert (intent["status"], written["total_cost_microdollars"]) == ("done", 0) and not lease.settles()
    assert held.row().finalized_generation_id == written["id"]
    assert held.older()["cost_microdollars"] == 0 and len(held.database.generation_records) == 1


@pytest.mark.parametrize("mode", MODES)
def test_a_marked_refund_that_an_intent_has_is_held_to_its_ticket_too(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    held = Held(env, kind="refund")
    _intent_of_an_older_process(held)
    held.settings.async_settle_enabled = False
    # A refund's intent is its answer, as before, where that is looked for first.
    status, told = held.ask("async_v1")
    assert status in {200, 202} and told["data"]["acceptance"]["status"] != "sync_required"
    held.settings.async_settle_enabled = True
    assert held.ask("async_v1")[1]["data"]["acceptance"]["status"] == "sync_required"
    row = dataclasses.replace(held.row(), key_hash="another")
    monkeypatch.setattr(held.store, "get_gateway_authorization", lambda _id: row)
    assert held.ask(mode) == _golden(mode, "unauthorized", "ticket_refused_signature_or_binding") and not lease.seen


@pytest.mark.parametrize("handoff", ["outbox", "memory"])
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", ["settle", "refund"])
def test_an_intent_whose_row_is_not_there_says_nothing_of_it(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: str, kind: str,
    handoff: str,
) -> None:
    """It may have been marked: what its intent proposed is then not its answer."""
    held = Held(env, kind=kind)
    held.hand_off(handoff)
    _intent_of_an_older_process(held)
    monkeypatch.setattr(held.store, "get_gateway_authorization", lambda _id: None)
    caplog.clear()
    assert held.ask(mode) == _golden("sync", "unavailable") and not lease.seen
    assert "async_settle.unavailable reason=authorization_missing" in caplog.text


@pytest.mark.parametrize(("mode", "handoff"), [("async_v1", "outbox"), ("async_v1", "memory"), ("sync", "outbox")])
@pytest.mark.parametrize("changed", [
    {"selected_endpoint_id": "openai/billing-v1@other/prepaid"}, {"model_id": "openai/other"},
    {"selected_usage_type": "BYOK"}, {"workspace_id": "ws-other"}, {"workspace_id": ""}, {"workspace_id": None},
    {"reservation_id": "res-other"}, {"reservation_id": None},
])
def test_a_marked_refunds_intent_is_at_what_its_row_let_in(
    env: Any, lease: Lease, mode: str, handoff: str, changed: dict[str, str],
) -> None:
    held = Held(env, kind="refund")
    kept = held.hand_off(handoff)
    _intent_of_an_older_process(held)
    held.settings.async_settle_enabled = False
    (at,) = kept
    if handoff == "outbox":
        kept[at].update(changed)
    else:
        kept[at] = dataclasses.replace(kept[at], row=dataclasses.replace(kept[at].row, **changed))
    assert held.ask(mode) == _golden(mode, "unauthorized", "ticket_refused_signature_or_binding") and not lease.seen


@pytest.mark.parametrize("mode", MODES)
def test_a_marked_settle_reads_its_row_once(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """Also where an older process left an intent, which is looked up more than once."""
    held = Held(env)
    _intent_of_an_older_process(held)
    seen = held.reads(monkeypatch)
    assert held.ask(mode)[0] == 200 and len(lease.settles()) == 1 and len(seen) == 1


def _refused_then_replayed(held: Held, lease: Lease, body: dict[str, Any]) -> None:
    """Its older-wire copy carries no ticket, and finishes it."""
    for mode in MODES:
        assert held.ask(mode, body) == _golden(mode, "unauthorized", "ticket_refused_signature_or_binding")
    assert not lease.seen and not held.written()
    data = held.older()
    assert data == _golden("older_wire", "settled")[1]["data"] and not held.written()


def test_marked_sync_settle_signature_refused_then_older_wire_replay_finishes(env: Any, lease: Lease) -> None:
    held = Held(env)
    head, _, signature = held.sent["settlement_ticket"].rpartition(".")
    _refused_then_replayed(held, lease, {
        **held.sent, "settlement_ticket": f"{head}.{'B' if signature[0] == 'A' else 'A'}{signature[1:]}"})


def test_marked_sync_settle_binding_refused_then_older_wire_replay_finishes(env: Any, lease: Lease) -> None:
    held = Held(env)
    body = copy.deepcopy(held.sent)
    body["terminal"]["invocation_nonce"] = "another"
    _refused_then_replayed(held, lease, body)


# -- time ----------------------------------------------------------------------


class Clock:
    """The settle modules' clock, which only the test moves."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import time

        from trusted_router import storage_gcp_async_settle, storage_gcp_io

        self.now = 100.0
        self.real = time
        for module in (handler, storage_gcp_async_settle, storage_gcp_io):
            monkeypatch.setattr(module, "time", self)

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)


@pytest.mark.parametrize("mode", MODES)
def test_only_the_call_to_the_lease_may_go_past_the_routes_two_seconds(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    held = Held(env)
    clock = Clock(monkeypatch)
    read, handle = held.store.get_gateway_authorization, lease.handle
    work = 1.5

    def reads(authorization_id: str) -> Any:
        clock.now += work
        return read(authorization_id)

    def slow(request: httpx.Request) -> httpx.Response:
        clock.now += 1.5
        return handle(request)

    monkeypatch.setattr(held.store, "get_gateway_authorization", reads)
    monkeypatch.setattr(gateway, "_fastpath_client", fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(slow)))
    assert held.ask(mode)[0] == 200 and len(lease.settles()) == 1
    # Its own work took it all: the lease is not asked.
    work = 2.0
    assert held.ask(mode) == _golden("sync", "unavailable") and len(lease.settles()) == 1


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("work", ["making the record", "hashing it"])
def test_no_lease_is_asked_once_the_record_took_the_two_seconds(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str, work: str,
) -> None:
    held, clock = Held(env), Clock(monkeypatch)
    do = fastpath_settle.full_record_v1 if work == "making the record" else hashlib.sha256

    def slow(*args: Any, **kwargs: Any) -> Any:
        clock.now += 2.0
        return do(*args, **kwargs)

    if work == "making the record":
        monkeypatch.setattr(fastpath_settle, "full_record_v1", slow)
    else:
        monkeypatch.setattr(fastpath_settle, "hashlib", SimpleNamespace(sha256=slow))
    assert held.ask(mode) == _golden("sync", "unavailable") and not lease.seen


def _slower(module: Any, name: str, monkeypatch: pytest.MonkeyPatch, pause: Any) -> None:
    """Have `module` take its time over each call of `name`."""
    do = getattr(module, name)

    def slow(*args: Any, **kwargs: Any) -> Any:
        pause()
        return do(*args, **kwargs)

    monkeypatch.setattr(module, name, slow)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("work", ["the record in base64", "the body around it", "finding the front doors"])
def test_no_lease_is_asked_once_sending_the_settle_took_the_two_seconds(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str, work: str,
) -> None:
    """All that is done before the settle leaves is its own work."""
    held, clock, took = Held(env), Clock(monkeypatch), 2.0

    def pause() -> None:
        clock.now += took

    def front_doors(_budget: float) -> tuple[str, ...]:
        if work == "finding the front doors":
            pause()
        return (DOOR,)

    monkeypatch.setattr(gateway, "_fastpath_client", fd.FrontDoorClient(
        front_doors, timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(lease.handle)))
    if work == "the record in base64":
        _slower(fd, "_bytes", monkeypatch, pause)
    elif work == "the body around it":
        spelling = SimpleNamespace(dumps=json.dumps, loads=json.loads, JSONDecodeError=json.JSONDecodeError)
        _slower(spelling, "dumps", monkeypatch, pause)
        monkeypatch.setattr(fd, "json", spelling)
    assert held.ask(mode) == _golden("sync", "unavailable") and not lease.seen
    took = 0.5
    assert held.ask(mode)[0] == 200 and len(lease.settles()) == 1


@pytest.mark.parametrize("mode", MODES)
def test_reading_the_leases_answer_is_the_settles_own_work(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    held, clock, handle, took = Held(env), Clock(monkeypatch), lease.handle, 2.0

    def slow(request: httpx.Request) -> httpx.Response:
        clock.now += 5.0
        return handle(request)

    def pause() -> None:
        clock.now += took

    monkeypatch.setattr(gateway, "_fastpath_client", fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(slow)))
    _slower(fd, "_strict_json", monkeypatch, pause)
    assert held.ask(mode) == _golden("sync", "unavailable") and len(lease.settles()) == 1
    took = 1.9
    assert held.ask(mode)[0] == 200


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("reading", "asked"), [(1.9, 2), (2.0, 1)])
def test_a_settle_not_published_is_sent_on_while_its_own_time_lasts(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str, reading: float, asked: int,
) -> None:
    """What a front door takes to say that it could not publish is the lease's
    time, however long. Reading that is the settle's own, and once it is spent
    the other front door is not asked."""
    held, clock, handle, seen = Held(env), Clock(monkeypatch), lease.handle, []

    def slow(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.netloc.decode(), request.content))
        clock.now += 5.0
        return handle(request) if len(seen) == 2 else httpx.Response(200, json={"Status": "failed", "Unpublished": True})

    def pause() -> None:
        clock.now += reading if len(seen) == 1 else 0.0

    doors = (DOOR, "10.9.9.9:8080")
    monkeypatch.setattr(gateway, "_fastpath_client", fd.FrontDoorClient(
        lambda _budget: doors, timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(slow)))
    _slower(fd, "_strict_json", monkeypatch, pause)
    answer = held.ask(mode)
    assert [door for door, _sent in seen] == list(doors[:asked]) and len({sent for _door, sent in seen}) == 1
    if asked == 1:
        assert answer == _golden("sync", "unavailable") and not lease.seen
    else:
        assert answer == _won(held, mode) and len(lease.settles()) == 1
    assert not held.written()


@pytest.mark.parametrize(("mode", "answer", "status"), [
    ("async_v1", "won", 200), ("async_v1", "undecided", 200), ("async_v1", "written", 409),
    ("sync", "won", 200), ("sync", "written", 200),
])
def test_an_answer_that_is_late_once_it_is_made_is_a_retry(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str, answer: str, status: int,
) -> None:
    held = Held(env)
    if answer == "written":
        assert held.ask("sync")[0] == 200
        write_winner(held.database, "auth-v1", lease.settles()[0])
    lease.instead = {"Status": "failed"} if answer == "undecided" else None
    clock, took = Clock(monkeypatch), 1.9
    for name in ("JSONResponse", "SettlementResponse", "api_error"):
        def slow(*args: Any, _make: Any = getattr(handler, name), **kwargs: Any) -> Any:
            clock.now += took
            return _make(*args, **kwargs)

        monkeypatch.setattr(handler, name, slow)
    assert held.ask(mode)[0] == status
    took = 2.0
    assert held.ask(mode) == _golden("sync", "unavailable")


@pytest.mark.parametrize(("mode", "answer", "in_time"), [
    ("async_v1", "won", (200, None)), ("sync", "won", (200, None)),
    ("async_v1", "recorded", (200, None)), ("sync", "recorded", (503, "lease_recorded")),
    ("async_v1", "written", (409, None)), ("sync", "written", (200, None)),
])
def test_an_answer_that_is_late_by_its_own_work_is_a_retry(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    mode: str, answer: str, in_time: tuple[int, str | None],
) -> None:
    """As any other settle's, a refusal's and a retry's too, by whatever of it comes
    after the lease's answer. What the lease took is not counted, and one that is
    late is told of once."""
    from trusted_router.services import fastpath_marked

    held = Held(env)
    if answer == "written":
        assert held.ask("sync")[0] == 200
        write_winner(held.database, "auth-v1", lease.settles()[0])
    clock, handle, settle = Clock(monkeypatch), lease.handle, fastpath_marked.settle
    lease.instead = {"Status": "recorded"} if answer == "recorded" else None

    def slow(request: httpx.Request) -> httpx.Response:
        clock.now += 5.0
        return handle(request)

    def asked(*args: Any, **kwargs: Any) -> Any:
        try:
            return settle(*args, **kwargs)
        finally:
            clock.now += late

    monkeypatch.setattr(gateway, "_fastpath_client", fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(slow)))
    monkeypatch.setattr(fastpath_marked, "settle", asked)
    for took, (status, reason) in ((1.9, in_time), (2.0, (503, "deadline_exceeded"))):
        late = took
        caplog.clear()
        assert held.ask(mode)[0] == status
        told = [each.getMessage().partition("reason=")[2] for each in caplog.records
                if each.getMessage().startswith("async_settle.unavailable")]
        assert told == ([reason] if reason else [])


@pytest.mark.parametrize("mode", MODES)
def test_the_zero_cost_records_of_a_settled_row_have_the_two_seconds_too(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from trusted_router import storage_gcp_io

    held, clock, deadlines = Held(env), Clock(monkeypatch), []
    lease.instead = {"Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0}
    record = type(held.store).typed_record_zero_reap_settle

    def failing_once(store: Any, *args: Any, **kwargs: Any) -> Any:
        deadlines.append(storage_gcp_io._SPANNER_RPC_DEADLINE.get())
        if len(deadlines) == 1:
            raise ServiceUnavailable("down")
        return record(store, *args, **kwargs)

    monkeypatch.setattr(type(held.store), "typed_record_zero_reap_settle", failing_once)
    for _ in range(2):
        held.ask(mode)
    assert deadlines == [clock.now + 2.0] * 2 and len(lease.settles()) == 1


def test_what_follows_the_leases_answer_has_what_is_left_of_the_two_seconds(
    env: Any, lease: Lease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import storage_gcp_io

    held = Held(env)
    clock = Clock(monkeypatch)
    handle, deadlines = lease.handle, []
    finalize = type(held.store).typed_finalize_leased_result

    def slow(request: httpx.Request) -> httpx.Response:
        clock.now += 1.5
        return handle(request)

    def finalized(store: Any, *args: Any, **kwargs: Any) -> Any:
        deadlines.append(storage_gcp_io._SPANNER_RPC_DEADLINE.get())
        clock.now += 2.0
        return finalize(store, *args, **kwargs)

    monkeypatch.setattr(gateway, "_fastpath_client", fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(slow)))
    monkeypatch.setattr(type(held.store), "typed_finalize_leased_result", finalized)
    lease.instead = {"Status": "won", "Kind": "refund", "Charge": 0}
    started = clock.now
    assert held.ask("sync") == _golden("sync", "unavailable")
    assert deadlines == [started + 2 + 1.5]


def test_a_budget_moves_by_what_the_lease_took() -> None:
    now = 10.0
    budget = fastpath_marked.Budget(12.0, lambda: now)
    assert budget.ask()
    now = 11.5
    budget.asked()
    assert budget.deadline == 13.5 and not budget.spent()
    # One that it was not stopped for moves nothing.
    now = 13.4
    budget.asked()
    assert budget.deadline == 13.5
    now = 13.5
    assert budget.spent() and not budget.ask()
    now = 14.0
    budget.asked()
    assert budget.deadline == 13.5


# -- the route -----------------------------------------------------------------


@pytest.fixture(scope="module")
def client() -> Any:
    from tests.test_async_settle_ticket import settings

    return _client(settings(settle_outbox_enabled=True))


@pytest.mark.parametrize("took", [0.5, 3.0])
def test_the_gate_is_told_when_the_front_door_failed_however_long_it_took(
    env: Any, lease: Lease, client: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    took: float,
) -> None:
    from trusted_router.routes import settlements

    held = Held(env)
    clock = Clock(monkeypatch)
    monkeypatch.setattr(settlements, "time", clock)
    handle = lease.handle

    def slow(request: httpx.Request) -> httpx.Response:
        clock.now += took
        return handle(request)

    monkeypatch.setattr(gateway, "_fastpath_client", fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=60.0, clock=lambda: 0.0, transport=httpx.MockTransport(slow)))
    lease.instead = {"Status": "failed"}
    client.app.state.settings, client.app.state.async_settle = held.settings, held.runtime
    caplog.set_level("INFO")
    answer = client.post("/v1/internal/gateway/settle", json=held.sent, headers={"X-TR-Settlement-Mode": "sync"})
    assert (answer.status_code, answer.headers["Retry-After"]) == (503, "1")
    assert [r for r in caplog.records if r.getMessage().startswith("billing.settle_frontdoor_failed ")]


@pytest.mark.parametrize("mode", MODES)
def test_leased_not_streaming_marked_settle_works_with_streamed_false(
    env: Any, lease: Lease, mode: str,
) -> None:
    held = Held(env, streamed=False, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON)
    assert held.row().stage_d_reason == NOT_STREAMING_SNAPSHOT_REASON
    assert held.row().lease_mark == "settle"
    status, body = held.ask(mode)
    assert status == 200
    assert not held.written()
    (sent,) = lease.settles()
    assert sent["Origin"] == mode and sent["Charge"] == 2
    record = json.loads(base64.b64decode(sent["Full"]))
    assert record["v"] == 1
    assert json.loads(record["authorization"]["payload"])["stage_d_reason"] == NOT_STREAMING_SNAPSHOT_REASON
    assert json.loads(record["authorization"]["payload"])["lease_mark"] == "settle"
    assert json.loads(record["generation"]["payload"])["streamed"] is False
    assert json.loads(record["activity"]["payload"])["streamed"] is False
    assert json.loads(record["benchmark"]["payload"])["streamed"] is False
    if mode == "async_v1":
        assert body["data"]["acceptance"]["status"] == "duplicate"
        assert body["data"]["trusted_router_settlement"]["settlement_status"] == "settled"
    else:
        assert body["data"]["finalization_outcome"] == "settled"
        assert body["data"]["cost_microdollars"] == 2


def test_leased_not_streaming_marked_refund_on_async_and_sync(env: Any, lease: Lease) -> None:
    held = Held(env, kind="refund", streamed=False, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON)
    status, body = held.ask("async_v1")
    assert status == 200 and body["data"]["acceptance"]["status"] == "sync_required"
    assert not lease.seen and not held.written()

    status, body = held.ask("sync")
    assert status == 200
    assert body["data"]["trusted_router_settlement"]["settlement_status"] == "refunded"
    assert [path for path, _sent in lease.seen] == ["/v1/refund"]
    assert held.row().settled and held.row().finalization_outcome == "refunded"
    assert held.row().finalized_cost_microdollars == 0


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("streamed", [False, True], ids=["non-stream", "stream"])
def test_leased_messages_marked_settle_honours_ticket_even_after_percent_zero(
    env: Any, lease: Lease, mode: str, streamed: bool,
) -> None:
    held = Held(env, streamed=streamed, route_type="messages", stage_d_reason=MESSAGES_SNAPSHOT_REASON)
    # Percent returns to 0 after issuance: an already-issued ticket is still honoured.
    assert held.settings.fastpath_messages_percent == 0
    assert held.row().stage_d_reason == MESSAGES_SNAPSHOT_REASON
    assert held.row().lease_mark == "settle"
    status, body = held.ask(mode)
    assert status == 200
    assert not held.written()
    (sent,) = lease.settles()
    assert sent["Origin"] == mode and sent["Charge"] == 2
    record = json.loads(base64.b64decode(sent["Full"]))
    assert record["v"] == 1
    assert json.loads(record["authorization"]["payload"])["stage_d_reason"] == MESSAGES_SNAPSHOT_REASON
    assert json.loads(record["authorization"]["payload"])["lease_mark"] == "settle"
    assert json.loads(record["generation"]["payload"])["route_type"] == "messages"
    assert json.loads(record["generation"]["payload"])["streamed"] is streamed
    assert json.loads(record["activity"]["payload"])["streamed"] is streamed
    assert json.loads(record["benchmark"]["payload"])["route_type"] == "messages"
    assert json.loads(record["benchmark"]["payload"])["streamed"] is streamed
    if mode == "async_v1":
        assert body["data"]["acceptance"]["status"] == "duplicate"
        assert body["data"]["trusted_router_settlement"]["settlement_status"] == "settled"
    else:
        assert body["data"]["finalization_outcome"] == "settled"
        assert body["data"]["cost_microdollars"] == 2


@pytest.mark.parametrize("streamed", [False, True], ids=["non-stream", "stream"])
def test_leased_messages_marked_refund_on_async_and_sync(env: Any, lease: Lease, streamed: bool) -> None:
    held = Held(env, kind="refund", streamed=streamed, route_type="messages", stage_d_reason=MESSAGES_SNAPSHOT_REASON)
    status, body = held.ask("async_v1")
    assert status == 200 and body["data"]["acceptance"]["status"] == "sync_required"
    assert not lease.seen and not held.written()

    status, body = held.ask("sync")
    assert status == 200
    assert body["data"]["trusted_router_settlement"]["settlement_status"] == "refunded"
    assert [path for path, _sent in lease.seen] == ["/v1/refund"]
    assert held.row().settled and held.row().finalization_outcome == "refunded"
    assert held.row().finalized_cost_microdollars == 0
