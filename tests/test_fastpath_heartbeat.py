"""A leased stream's heartbeat, forwarded to the fast path's front door
(docs/design/fast-admission-streams.md, increment 1).

The route runs today's transaction on the row unchanged and then, for a row
with a lease's envelope only, sends the heartbeat to a front door. These
tests drive the real route over the fake store, with a real
FrontDoorClient whose transport is a fake front door, so what crosses the
wire is checked as bytes.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import inspect
import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from tests.fakes.spanner import FakeSpannerDatabase, _ParamTypes, make_fake_store
from tests.test_stage_d_heartbeat import NOW, _boot, _boot_auth_header, _json, _literal, _request
from trusted_router.config import Settings
from trusted_router.errors import ExpectedHTTPException
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayHeartbeatRequest
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.services import fastpath_heartbeat as fh
from trusted_router.services import shape_counts
from trusted_router.stage_d import canonical_pricing_snapshot, endpoint_pricing_document
from trusted_router.storage import configure_store
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_gcp_authorize import reap_expired_reservations_result
from trusted_router.storage_gcp_counter_dml import insert_reservation
from trusted_router.storage_gcp_request_records import (
    AuthorizationDataError,
    insert_gateway_authorization,
    mark_gateway_authorization_settled,
)
from trusted_router.storage_gcp_stage_d import HeartbeatResult
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType

ENVELOPE = "sealed-envelope-v1"
AUTH_ID = "gwa-stage-d-fixture"
DOOR = "10.0.0.1:8080"
# Go writes nanoseconds; the answer's expires_at_ms floors to the millisecond.
DEADLINE = "2026-09-02T00:00:30.123456789Z"
DEADLINE_MS = 1788307230123


HANG_GUARD_SECONDS = 120.0
# A fake clock's first reading, between two tenths of a second: a start rounded
# to a whole second or to a tenth shows in what is left of a budget.
STARTED = 100.53125


class _Door:
    """A fake front door: an answer per call, in order, and every request's
    path and body bytes."""

    def __init__(
        self,
        *answers: dict[str, Any],
        on_call: Callable[[int, httpx.Request], None] | None = None,
    ) -> None:
        self.answers = list(answers)
        self.on_call = on_call
        self.seen: list[tuple[str, bytes]] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.seen.append((request.url.path, request.content))
            if self.on_call is not None:
                self.on_call(len(self.seen), request)
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
            return httpx.Response(200, json=answer)

        return httpx.MockTransport(handle)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(raw) for _path, raw in self.seen]


def _client(
    door: _Door,
    *,
    timeout: float = HANG_GUARD_SECONDS,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> fd.FrontDoorClient:
    if clock is None:
        now = [STARTED]

        def clock() -> float:
            return now[0]

        if sleep is None:
            def sleep(seconds: float) -> None:
                now[0] += seconds

    elif sleep is None:
        sleep = time.sleep
    return fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=timeout,
        clock=clock, transport=door.transport(), sleep=sleep,
    )


def test_a_client_told_no_clock_counts_elapsed_time() -> None:
    """The clocks of the tests below are theirs. Its own goes on while a call
    waits for an answer, which a clock of the process's work would not."""
    defaults = inspect.signature(fd.FrontDoorClient).parameters
    assert defaults["clock"].default is time.monotonic
    assert defaults["sleep"].default is time.sleep


def _sleeps_take(monkeypatch: pytest.MonkeyPatch, advance: Callable[[float], None]) -> None:
    """A direct time.sleep of the request's own thread, or of a call's worker,
    moves the fake clock. So does a wait of the request's thread with a limit,
    but for those on the front door's own events."""
    request, real, wait = threading.current_thread(), time.sleep, threading.Condition.wait

    def sleep(seconds: float) -> None:
        thread = threading.current_thread()
        (advance if thread is request or thread.name == "fastpath-front-door" else real)(seconds)

    def limited_wait(condition: threading.Condition, timeout: float | None = None) -> bool:
        if threading.current_thread() is request and timeout not in (None, HANG_GUARD_SECONDS):
            advance(timeout or 0)
            timeout = 0
        return wait(condition, timeout)

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(threading.Condition, "wait", limited_wait)


class _Threading(SimpleNamespace):
    """The threading module, but for what the test gives."""

    def __getattr__(self, name: str) -> Any:
        return getattr(threading, name)


def _patch_events(
    monkeypatch: pytest.MonkeyPatch,
    on_wait: Callable[[threading.Event, float | None], bool] | None = None,
    joins: list[float | None] | None = None,
) -> list[threading.Event]:
    """Intercept FrontDoorClient._call's done event, and any wait for its
    worker to end, without touching stdlib threading."""
    events: list[threading.Event] = []

    class _Worker(threading.Thread):
        def join(self, timeout: float | None = None) -> None:
            if joins is not None:
                joins.append(timeout)
            super().join(timeout)

    class _ControlledEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            if on_wait is not None:
                return on_wait(self, timeout)
            return threading.Event.wait(self, HANG_GUARD_SECONDS)

    def make_event() -> threading.Event:
        event = _ControlledEvent()
        events.append(event)
        return event

    monkeypatch.setattr(fd, "threading", _Threading(Event=make_event, Thread=_Worker))
    return events


def _authorization(*, leased: bool, boot_kid: str) -> GatewayAuthorization:
    return GatewayAuthorization(
        id=AUTH_ID,
        workspace_id="workspace",
        key_hash="key",
        model_id="model",
        provider="anthropic",
        usage_type=UsageType.CREDITS,
        estimated_microdollars=300,
        credit_reservation_id="reservation",
        pricing_snapshot=_literal("pricing_document.json").decode().strip(),
        heartbeat_seq=0,
        stage_d_reason="ok",
        stage_d_prompt_tokens=100,
        stage_d_max_output_tokens=100,
        stage_d_boot_kid=boot_kid,
        fastpath_envelope=ENVELOPE if leased else None,
        fastpath_end_of_life="2026-09-02T02:20:30Z" if leased else None,
    )


def _store(*, leased: bool) -> tuple[FakeSpannerDatabase, Any, Any]:
    """The fake store with one Stage D row, leased or not (a leased row's
    reservation holds nothing, as _authorize_gateway_leased writes it), and
    the boot that signs its heartbeats."""
    private, boot = _boot("boot-a", "sha256:" + "aa" * 32)
    store, db = make_fake_store(request_record_write_mode="typed")
    db.now = NOW
    configure_store(store)
    authorization = _authorization(leased=leased, boot_kid=boot.kid)
    hold = 0 if leased else 300

    def seed(transaction: Any) -> None:
        insert_reservation(
            transaction,
            _ParamTypes,
            reservation_id="reservation",
            workspace_id="workspace",
            key_hash="key",
            ws_shard=0,
            credit_shard=0,
            key_shard=0,
            credit_reserved_micro=hold,
            key_reserved_micro=hold,
            hold_usage_type="Credits",
            authorization_id=AUTH_ID,
            idempotency_scope=None,
            idempotency_fingerprint=None,
            expires_at=NOW + timedelta(seconds=30),
        )
        insert_gateway_authorization(
            transaction, _ParamTypes, authorization, created_at=NOW, lease_id="lease-a" if leased else None,
        )

    db.run_in_transaction(seed)
    store.observe_gateway_boot(boot)
    return db, private, boot


def _raw(seq: int = 1, *, output_tokens: int = 10, input_tokens: int | None = None) -> bytes:
    body = json.loads(_literal("heartbeat_request.json"))
    body["seq"] = seq
    body["usage"]["output_tokens"] = output_tokens
    if input_tokens is not None:
        body["usage"]["input_tokens"] = input_tokens
    return json.dumps(body, separators=(",", ":")).encode()


def _beat(private: Any, boot: Any, raw: bytes, settings: Settings | None = None) -> dict[str, Any]:
    body = GatewayHeartbeatRequest.model_validate_json(raw)
    settings = settings or Settings(environment="test")
    with shape_counts.heartbeat_compared(on=settings.fastpath_heartbeat_rules) as compared:
        return gateway._heartbeat_gateway_sync(
            _request(_boot_auth_header(private, boot, raw)), body, settings, raw, compared,
        )


def _canonical(raw: bytes) -> bytes:
    body = GatewayHeartbeatRequest.model_validate_json(raw)
    return json.dumps(body.model_dump(exclude_none=True), sort_keys=True, separators=(",", ":")).encode()


def _use(monkeypatch: pytest.MonkeyPatch, client: fd.FrontDoorClient | None) -> None:
    """One client for both, so that a door sees a heartbeat and a check in order."""
    monkeypatch.setattr(gateway, "_fastpath_front_door", lambda _settings: client)
    monkeypatch.setattr(gateway, "_fastpath_checks", lambda _settings: client)


def _ends() -> list[str]:
    """What the heartbeats came to while the owner's rules were compared with the row's."""
    totals = shape_counts.HEARTBEAT_RULES.totals()
    arrived = totals.pop("arrived", 0)
    assert sum(totals.values()) == arrived
    return [word for word, number in totals.items() for _ in range(number)]


def _apart(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for m in caplog.messages if m.startswith("fastpath.heartbeat_rules_apart ")]


def _forget() -> None:
    shape_counts.HEARTBEATS.clear()
    shape_counts.HEARTBEAT_RULES.clear()


ACCEPT = {"Status": "accepted", "Deadline": DEADLINE}
RETRY = {"Status": "retry"}

# The basis a hold's first heartbeat carries, as bytes (design section 4.5).
EXPECTED_BASIS = (
    '{"app_markup_basis_points":0,"authorization_id":"gwa-stage-d-fixture",'
    '"boot":"' + base64.b64encode(b"boot-a").decode() + '",'
    '"endpoint_id":"anthropic/test","estimate":300,"key_hash":"key","model_id":"model",'
    '"price":{"endpoint_id":"anthropic/test","price_history_version":1,'
    '"rates":{"cache_creation_micro_per_million":1250000,"cached_input_micro_per_million":100000,'
    '"input_micro_per_million":1000000,"output_micro_per_million":2000000},'
    '"request_fee_micro":0,"rounding":"half_up_per_million",'
    '"tiers":[{"max_prompt_tokens":200000,"rates":{"cache_creation_micro_per_million":1250000,'
    '"cached_input_micro_per_million":100000,"input_micro_per_million":1000000,'
    '"output_micro_per_million":2000000}},{"max_prompt_tokens":null,"rates":'
    '{"cache_creation_micro_per_million":2500000,"cached_input_micro_per_million":200000,'
    '"input_micro_per_million":2000000,"output_micro_per_million":3000000}}]},'
    '"pricing_snapshot_sha256":"'
    + hashlib.sha256(_literal("pricing_document.json").decode().strip().encode()).hexdigest()
    + '","provider":"anthropic","receipt_fee_basis_points":0,'
    '"stage_d_max_output_tokens":100,"stage_d_prompt_tokens":100,"v":1,"workspace_id":"workspace"}'
).encode()


# -- the route ---------------------------------------------------------------


def test_an_accepted_leased_heartbeat_answers_the_owners_deadline_and_todays_figures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    raw = _raw()

    answer = _beat(private, boot, raw)

    assert answer == {"accepted": True, "seq": 1, "expires_at_ms": DEADLINE_MS, "cap_micro": 300, "running_micro": 120}
    # Today's transaction ran unchanged first.
    stored = db.gateway_authorizations[AUTH_ID]
    assert stored["heartbeat_seq"] == 1
    assert stored["selected_endpoint_id"] == "anthropic/test"
    assert [path for path, _ in door.seen] == ["/v1/heartbeat"]


def test_a_prompt_above_its_estimate_reaches_the_owner_clamped_to_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row's transaction lets a prompt above its estimate (100) raise the
    cap (300) by that excess, so a 400-token prompt with 10 output tokens
    (420) runs on. The owner bounds a hold's running charge by the cap and
    never sees the prompt, so it is sent the charge clamped to the cap: what
    its reap would charge either way. The enclave is told the true figure."""
    _db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))

    answer = _beat(private, boot, _raw(input_tokens=400))

    assert answer == {"accepted": True, "seq": 1, "expires_at_ms": DEADLINE_MS, "cap_micro": 300, "running_micro": 420}
    body = door.bodies()[0]
    assert body["Running"] == 300 and body["Usage"] == 410


def test_the_first_heartbeat_sends_exact_bytes_with_the_basis_and_no_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    raw = _raw()
    _beat(private, boot, raw)

    digest = hashlib.sha256(_canonical(raw)).digest()
    # The hash is the row's own heartbeat_hash, as bytes.
    assert digest == bytes.fromhex(db.gateway_authorizations[AUTH_ID]["heartbeat_hash"])
    expected = (
        '{"Envelope":"sealed-envelope-v1","GatewaySeq":1,'
        f'"Hash":"{base64.b64encode(digest).decode()}","Usage":110,"Running":120,'
        f'"Basis":"{base64.b64encode(EXPECTED_BASIS).decode()}"}}'
    ).encode()
    assert door.seen == [("/v1/heartbeat", expected)]


def test_the_basis_is_the_canonical_document_of_the_row() -> None:
    authorization = _authorization(leased=True, boot_kid="boot-a")
    assert fh.basis(authorization, selected_endpoint_id="anthropic/test") == EXPECTED_BASIS


def test_a_later_heartbeat_carries_no_basis_and_its_own_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    _db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    _beat(private, boot, _raw(1))
    second = _raw(2, output_tokens=20)
    answer = _beat(private, boot, second)

    assert answer["seq"] == 2 and answer["running_micro"] == 140
    body = door.bodies()[1]
    # No echoed deadline: EchoGranted has the owner take the one it last
    # granted (docs/design/fast-admission-streams.md section 4.6, increment 4).
    assert set(body) == {"Envelope", "GatewaySeq", "Hash", "Usage", "Running", "EchoGranted"}
    assert body["EchoGranted"] is True
    assert "EchoGranted" not in door.bodies()[0]
    assert body["GatewaySeq"] == 2 and body["Usage"] == 120 and body["Running"] == 140
    assert base64.b64decode(body["Hash"]) == hashlib.sha256(_canonical(second)).digest()


def test_a_replay_is_forwarded_again_with_the_same_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner may not have the first attempt: a replay the transaction
    answers read-only still goes to the front door, byte for byte. The first
    request's send and its resend are both answered retry here, so it is a
    503 and the enclave's replay is what lands."""
    _db, private, boot = _store(leased=True)
    door = _Door(RETRY, RETRY, ACCEPT)
    _use(monkeypatch, _client(door))
    raw = _raw()
    with pytest.raises(HTTPException) as first:
        _beat(private, boot, raw)
    assert first.value.status_code == 503
    assert _beat(private, boot, raw)["expires_at_ms"] == DEADLINE_MS
    assert len(door.seen) == 3 and door.seen[0] == door.seen[1] == door.seen[2]


# -- a front door's retry, resent once within the budget ---------------------
#
# 2026-11-16 (Sentry QUILL-ROUTER-EE): an owner whose Pub/Sub acknowledgements
# ran past the front door's 500 ms owner wait answered retry, and the route
# answered 503 though the record was acknowledged moments later. The client
# now sends a heartbeat answered retry once more, the same bytes, within the
# same budget; the owner answers it as a replay of the first.


@pytest.mark.parametrize("damage", [
    {"delivered_usage": '{"input_tokens":1}'}, {"delivered_usage": None}, {"delivered_usage": "{"},
    {"delivered_usage": "[]"}, {"delivered_usage": "{}"}, {"delivered_usage": '{"input_tokens":null}'}, {"delivered_usage": '{"input_tokens":1e400}'},
    {"delivered_usage": '{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":100,'
                        '"output_tokens":10.8,"price_tier_input_tokens":0,"reasoning_tokens":0}'},
    {"delivered_usage": '{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":100,'
                        '"output_tokens":-1,"price_tier_input_tokens":0,"reasoning_tokens":0}'},
    {"selected_endpoint_id": "another/endpoint"}, {"selected_endpoint_id": None},
    {"heartbeat_seq": None}, {"heartbeat_seq": 0}, {"heartbeat_seq": -1},
    {"heartbeat_seq": None, "selected_endpoint_id": None}, {"heartbeat_seq": 0, "selected_endpoint_id": None},
], ids=str)
@pytest.mark.parametrize("leased", [True, False])
def test_a_replay_that_its_row_does_not_bear_out_is_a_retry(
    monkeypatch: pytest.MonkeyPatch, damage: dict[str, Any], leased: bool,
) -> None:
    """The row has the replay's hash, and what it says of the usage, or of what
    served it, is another's: its charge would be too."""
    db, private, boot = _store(leased=leased)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    _beat(private, boot, _raw())
    sent = len(door.seen)
    stored = db.gateway_authorizations[AUTH_ID]
    kept = {name: stored[name] for name in damage}
    stored.update(damage)
    with pytest.raises(AuthorizationDataError) as broken:
        _beat(private, boot, _raw())
    assert (broken.value.owner, broken.value.authorization_id) == (("workspace", "key"), AUTH_ID)
    assert "input_tokens" not in str(broken.value) and len(door.seen) == sent
    if set(damage) != {"selected_endpoint_id"}:
        # Nor can the next be held to what it is to be more than.
        with pytest.raises(AuthorizationDataError):
            _beat(private, boot, _raw(2, output_tokens=20))
    stored.update(kept)
    assert _beat(private, boot, _raw())["accepted"] is True


@pytest.mark.parametrize("leased", [True, False])
@pytest.mark.parametrize(("seq", "after"), [(-1, 0), ("0", 0), ("1", 1)], ids=str)
def test_the_count_of_an_unmarked_row_is_read_as_before(
    monkeypatch: pytest.MonkeyPatch, seq: Any, after: int, leased: bool,
) -> None:
    """One that nothing writes, in its column or as a text in its payload alone,
    ends no stream."""
    db, private, boot = _store(leased=leased)
    _use(monkeypatch, _client(_Door(ACCEPT)))
    if after:
        _beat(private, boot, _raw())
    stored = db.gateway_authorizations[AUTH_ID]
    if isinstance(seq, int):
        stored["heartbeat_seq"] = seq
    else:
        stored["heartbeat_seq"] = None
        stored["payload"] = json.dumps({**json.loads(stored["payload"]), "heartbeat_seq": seq})
    assert _beat(private, boot, _raw(after + 1, output_tokens=20))["accepted"] is True
    assert db.gateway_authorizations[AUTH_ID]["heartbeat_seq"] == after + 1


def test_a_retry_then_an_accepted_resend_answers_the_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    """The positive control: retry once, then accepted. Without the resend
    this request is a 503 (the test above, before this change)."""
    db, private, boot = _store(leased=True)
    door = _Door(RETRY, ACCEPT)
    _use(monkeypatch, _client(door))
    raw = _raw()

    answer = _beat(private, boot, raw)

    assert answer == {"accepted": True, "seq": 1, "expires_at_ms": DEADLINE_MS, "cap_micro": 300, "running_micro": 120}
    # The resend is the first send byte for byte (the owner's replay key is
    # its seq and hash), and the row's transaction ran once.
    assert len(door.seen) == 2 and door.seen[0] == door.seen[1]
    assert db.gateway_authorizations[AUTH_ID]["heartbeat_seq"] == 1


def test_a_front_door_that_always_answers_retry_is_503_after_one_resend_within_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The negative control: every send answered retry, as an owner wait
    would (0.3 s each on the fake clock): two sends, never a third, then 503."""
    _db, private, boot = _store(leased=True)
    clock = [STARTED]
    waits: list[float | None] = []
    waiting = threading.Semaphore(0)

    def advance(seconds: float) -> None:
        clock[0] += seconds

    def wait(event: threading.Event, timeout: float | None) -> bool:
        waits.append(timeout)
        waiting.release()
        return threading.Event.wait(event, HANG_GUARD_SECONDS)

    def on_call(_index: int, _req: httpx.Request) -> None:
        # The answer takes its time once the request waits for it.
        assert waiting.acquire(timeout=HANG_GUARD_SECONDS)
        advance(0.3)

    _patch_events(monkeypatch, wait)
    _sleeps_take(monkeypatch, advance)
    door = _Door(RETRY, on_call=on_call)
    _use(monkeypatch, _client(door, timeout=1.5, clock=lambda: clock[0], sleep=advance))
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw())
    assert raised.value.status_code == 503 and raised.value.headers == {"Retry-After": "1"}
    assert raised.value.detail["error"]["message"] == "Stage D heartbeat owner unavailable; retry"
    # forward() logged why; the enclave retries. Not a Sentry error (QUILL-ROUTER-EE).
    assert isinstance(raised.value, ExpectedHTTPException)
    assert len(door.seen) == 2 and door.seen[0] == door.seen[1]
    assert clock[0] - STARTED == pytest.approx(0.6)
    assert waits == [pytest.approx(1.5), pytest.approx(1.2)]


TRACE = "97947552453ac21dc57168fd64afffe7"
OWNER_RETRY_MARK = "billing.heartbeat_owner_retry"


def _beat_traced(private: Any, boot: Any, raw: bytes) -> dict[str, Any]:
    """_beat, under a Cloud Run trace header."""
    body = GatewayHeartbeatRequest.model_validate_json(raw)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/internal/gateway/heartbeat",
            "headers": [
                (b"x-tr-boot-auth", _boot_auth_header(private, boot, raw).encode()),
                (b"x-cloud-trace-context", f"{TRACE}/99;o=1".encode()),
            ],
        }
    )
    return gateway._heartbeat_gateway_sync(
        request, body, Settings(environment="test"), raw, shape_counts.Compared(),
    )


def test_an_owner_retry_503_is_marked_under_its_trace(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Both sends answered `retry`: the 503 carries the mark the billing 5xx
    deploy gate pairs with its request log entry (2026-12-05)."""
    _db, private, boot = _store(leased=True)
    door = _Door(RETRY)
    _use(monkeypatch, _client(door))
    with caplog.at_level("INFO", logger="trusted_router.routes.internal.gateway"), pytest.raises(
        HTTPException
    ) as raised:
        _beat_traced(private, boot, _raw())
    assert raised.value.status_code == 503 and raised.value.headers == {"Retry-After": "1"}
    door_sends = len(door.seen)
    assert door_sends == 2
    (mark,) = [record for record in caplog.records if OWNER_RETRY_MARK in record.getMessage()]
    assert mark.levelname == "INFO" and mark.name == "trusted_router.routes.internal.gateway"
    assert mark.getMessage() == f"{OWNER_RETRY_MARK} authorization_id={AUTH_ID} seq=1 trace={TRACE}"


def test_a_retry_with_no_resend_writes_no_mark(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A budget too short for the resend (a revision's own setting can make
    it so) answers 503 after one `retry`: not the owner's proven state, so
    it stays unmarked and the gate counts it."""
    _db, private, boot = _store(leased=True)
    _patch_events(monkeypatch)
    door = _Door(RETRY)
    _use(monkeypatch, _client(door, timeout=0.3))
    with caplog.at_level("INFO", logger="trusted_router.routes.internal.gateway"), pytest.raises(
        HTTPException
    ) as raised:
        _beat_traced(private, boot, _raw())
    assert raised.value.status_code == 503
    assert len(door.seen) == 1
    assert OWNER_RETRY_MARK not in caplog.text


def test_a_retry_then_an_accepted_resend_writes_no_mark(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _db, private, boot = _store(leased=True)
    _use(monkeypatch, _client(_Door(RETRY, ACCEPT)))
    with caplog.at_level("INFO", logger="trusted_router.routes.internal.gateway"):
        _beat_traced(private, boot, _raw())
    assert OWNER_RETRY_MARK not in caplog.text


@pytest.mark.parametrize(
    "case",
    ["no_client", "unanswered", "basis_failed", "unknown_status", "malformed"],
)
def test_a_503_the_revision_may_cause_itself_writes_no_mark(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str,
) -> None:
    """Only a front door's `retry` is the owner's state. No client, no answer
    in the budget, a basis that failed, an unknown status or an unreadable
    answer may be the candidate revision's own doing, so its 503 stays
    unmarked and the gate counts it."""
    _db, private, boot = _store(leased=True)
    release: threading.Event | None = None
    events: list[threading.Event] = []
    if case == "no_client":
        _use(monkeypatch, None)
    elif case == "unanswered":
        entered, release = threading.Event(), threading.Event()
        gate = release

        def block(_n: int, _req: httpx.Request) -> None:
            entered.set()
            assert gate.wait(HANG_GUARD_SECONDS)

        def expire(event: threading.Event, timeout: float | None) -> bool:
            assert entered.wait(HANG_GUARD_SECONDS)
            if timeout is not None and timeout < 0.5:
                return False
            gate.set()
            return threading.Event.wait(event, HANG_GUARD_SECONDS)

        events = _patch_events(monkeypatch, expire)
        _use(monkeypatch, _client(_Door(ACCEPT, on_call=block), timeout=0.05))
    elif case == "basis_failed":
        _use(monkeypatch, _client(_Door(ACCEPT)))

        def broken(*_args: Any, **_kwargs: Any) -> bytes:
            raise ValueError("a price entry that does not encode")

        monkeypatch.setattr(fh, "basis", broken)
    elif case == "unknown_status":
        _use(monkeypatch, _client(_Door({"Status": "busy"})))
    else:
        _use(monkeypatch, _client(_Door({"Status": "accepted", "Deadline": "not a time"})))
    try:
        with caplog.at_level("INFO", logger="trusted_router.routes.internal.gateway"), pytest.raises(
            HTTPException
        ) as raised:
            _beat_traced(private, boot, _raw())
        assert raised.value.status_code == 503
        assert OWNER_RETRY_MARK not in caplog.text
        if release is not None:
            assert not release.is_set()
    finally:
        if release is not None:
            release.set()
            for event in events:
                assert threading.Event.wait(event, HANG_GUARD_SECONDS)


def test_forward_sets_owner_retry_only_for_a_front_doors_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_events(monkeypatch)
    authorization = _authorization(leased=True, boot_kid="boot-a")
    kwargs: dict[str, Any] = {
        "seq": 2, "digest": b"\0" * 32, "counts": {"input_tokens": 1, "output_tokens": 1},
        "running": 1, "selected_endpoint_id": "anthropic/test",
    }
    assert fh.forward(_client(_Door(RETRY)), authorization, **kwargs).owner_retry is True
    # One `retry` and no resend, the budget too short for it: not marked.
    short_door = _Door(RETRY)
    assert fh.forward(_client(short_door, timeout=0.3), authorization, **kwargs).owner_retry is False
    assert len(short_door.seen) == 1
    assert fh.forward(_client(_Door(ACCEPT)), authorization, **kwargs).owner_retry is False
    assert fh.forward(_client(_Door({"Status": "stale"})), authorization, **kwargs).owner_retry is False
    assert fh.forward(_client(_Door({"Status": "busy"})), authorization, **kwargs).owner_retry is False
    assert fh.forward(None, authorization, **kwargs).owner_retry is False


def test_a_resend_the_budget_cuts_short_is_503_by_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first retry answers at 0.7 s of a 1 s budget; the resend would take
    0.7 s too, past the 0.3 s left. The caller returns 503 while the resend is
    still blocked, proving the resend got only the remaining budget (a fresh
    1.0 s budget would release it and accept). The call begins late in a second
    of the clock, so the first answer is read in the next one."""
    _db, private, boot = _store(leased=True)
    began = 100.875
    clock = [began]
    first_waits, second_entered, release = threading.Event(), threading.Event(), threading.Event()
    waits: list[float | None] = []
    joins: list[float | None] = []

    def advance(seconds: float) -> None:
        clock[0] += seconds

    def on_call(call_index: int, _req: httpx.Request) -> None:
        if call_index == 1:
            assert first_waits.wait(HANG_GUARD_SECONDS)
            advance(0.7)
            return
        second_entered.set()
        assert release.wait(HANG_GUARD_SECONDS)

    def wait(event: threading.Event, timeout: float | None) -> bool:
        waits.append(timeout)
        if len(waits) == 1:
            first_waits.set()
            return threading.Event.wait(event, HANG_GUARD_SECONDS)
        assert second_entered.wait(HANG_GUARD_SECONDS)
        if timeout is not None and timeout < 0.7:
            advance(timeout)
            return False
        advance(0.7)
        release.set()
        return threading.Event.wait(event, HANG_GUARD_SECONDS)

    events = _patch_events(monkeypatch, wait, joins)
    _sleeps_take(monkeypatch, advance)
    door = _Door(RETRY, ACCEPT, on_call=on_call)
    _use(monkeypatch, _client(door, timeout=1.0, clock=lambda: clock[0], sleep=advance))
    try:
        with pytest.raises(HTTPException) as raised:
            _beat(private, boot, _raw())
        assert raised.value.status_code == 503
        assert not release.is_set()
        assert len(door.seen) == 2
        # Two waits, and the answer at the budget's end: nothing else took time.
        assert waits == [pytest.approx(1.0), pytest.approx(0.3)] and joins == []
        assert clock[0] - began == pytest.approx(1.0)
    finally:
        release.set()
        for event in events:
            assert threading.Event.wait(event, HANG_GUARD_SECONDS)


def test_the_resend_finds_the_first_sends_permit_free_with_one_permit_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first send's worker hands its permit back before it wakes the
    caller: with every other heartbeat permit held, the resend still gets
    one, where waking first left it 'every worker busy' and the stream a 503."""
    caller_done = threading.Event()
    events = _patch_events(monkeypatch)

    class _OrderedRelease(threading.BoundedSemaphore):
        def release(self, n: int = 1) -> None:
            # If the worker woke its caller before releasing, keep the permit
            # held until the caller finishes so the resend sees every worker busy.
            if events and events[-1].is_set():
                caller_done.wait(HANG_GUARD_SECONDS)
            super().release(n)

    door = _Door(RETRY, ACCEPT)
    client = fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=1.5, clock=lambda: STARTED,
        transport=door.transport(), sleep=lambda _s: None,
    )
    client._heartbeat_permits = _OrderedRelease(fd.HEARTBEAT_WORKERS)
    for _ in range(fd.HEARTBEAT_WORKERS - 1):
        assert client._heartbeat_permits.acquire(blocking=False)
    try:
        got = client.heartbeat(envelope="e", seq=2, digest=b"\x00" * 32, usage=1, running=1, basis=None)
    finally:
        caller_done.set()
        for event in events:
            assert threading.Event.wait(event, HANG_GUARD_SECONDS)
    assert got.status == "accepted" and got.resent
    assert len(door.seen) == 2


def test_a_resend_answered_with_a_refusal_is_that_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    _db, private, boot = _store(leased=True)
    _use(monkeypatch, _client(_Door(RETRY, {"Status": "stale"})))
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw())
    assert raised.value.status_code == 409
    assert raised.value.detail == _json("rejection_stale_seq.json")


@pytest.mark.parametrize("status", ["accepted", "stale", "decided", "deadline_passed", "rejected", "invalid", "busy"])
def test_only_retry_is_resent(status: str) -> None:
    answer = ACCEPT if status == "accepted" else {"Status": status}
    door = _Door(answer, ACCEPT)
    got = _client(door).heartbeat(envelope="e", seq=2, digest=b"\x00" * 32, usage=1, running=1, basis=None)
    assert got.status == status and not got.resent
    assert len(door.seen) == 1


def test_a_quick_retry_is_resent_only_after_the_resend_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lease whose publishes are failing refuses a new heartbeat at once
    and resumes them after a backoff: the resend waits until
    HEARTBEAT_RESEND_AFTER_SECONDS after the first send, not a moment
    longer, and within the budget."""
    _patch_events(monkeypatch)
    clock = [STARTED]
    slept: list[float] = []
    sent: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += seconds

    door = _Door(RETRY, ACCEPT, on_call=lambda _index, _request: sent.append(clock[0] - STARTED))
    client = fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=1.5, clock=lambda: clock[0], transport=door.transport(), sleep=sleep,
    )
    got = client.heartbeat(envelope="e", seq=2, digest=b"\x00" * 32, usage=1, running=1, basis=None)
    assert got.status == "accepted" and got.resent
    assert slept == [pytest.approx(fd.HEARTBEAT_RESEND_AFTER_SECONDS)]
    assert sent == [0.0, pytest.approx(fd.HEARTBEAT_RESEND_AFTER_SECONDS)]


def test_a_slow_retry_is_resent_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A retry that took the front door's owner wait is resent with no pause."""
    _patch_events(monkeypatch)
    clock = [STARTED]
    slept: list[float] = []
    door = _Door(RETRY, ACCEPT)
    inner = door.transport()

    def owner_wait(request: httpx.Request) -> httpx.Response:
        clock[0] += 0.5
        return inner.handle_request(request)

    client = fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=1.5, clock=lambda: clock[0],
        transport=httpx.MockTransport(owner_wait), sleep=slept.append,
    )
    got = client.heartbeat(envelope="e", seq=2, digest=b"\x00" * 32, usage=1, running=1, basis=None)
    assert got.status == "accepted" and got.resent
    assert slept == []


@pytest.mark.parametrize(("left", "resends"), [(0.9, False), (1.1, True)], ids=["under", "over"])
def test_no_resend_with_less_than_the_floor_of_the_budget_left(
    monkeypatch: pytest.MonkeyPatch, left: float, resends: bool,
) -> None:
    """A tenth of the floor on either side of it decides."""
    _patch_events(monkeypatch)
    clock = [STARTED]
    door = _Door(RETRY, ACCEPT)
    inner = door.transport()

    def late(request: httpx.Request) -> httpx.Response:
        clock[0] = STARTED + 1.5 - fd.HEARTBEAT_RESEND_FLOOR_SECONDS * left
        return inner.handle_request(request)

    client = fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=1.5, clock=lambda: clock[0], transport=httpx.MockTransport(late),
        sleep=lambda _s: pytest.fail("slept past the resend's time"),
    )
    got = client.heartbeat(envelope="e", seq=2, digest=b"\x00" * 32, usage=1, running=1, basis=None)
    if resends:
        assert got.status == "accepted" and got.resent
    else:
        assert got == fd.HeartbeatAnswer(status="retry", deadline=None, resent=False)
    assert len(door.seen) == (2 if resends else 1)


def test_the_resend_goes_to_the_next_front_door() -> None:
    """A front door that could not reach the owner is not the only way to
    it: the resend starts at the next serving front door in turn."""
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        address = request.url.netloc.decode()
        seen.append(address)
        return httpx.Response(200, json=RETRY if len(seen) == 1 else ACCEPT)

    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080", "10.0.0.2:8080"), timeout_seconds=HANG_GUARD_SECONDS,
        clock=lambda: STARTED, transport=httpx.MockTransport(handle), sleep=lambda _s: None,
    )
    got = client.heartbeat(envelope="e", seq=2, digest=b"\x00" * 32, usage=1, running=1, basis=None)
    assert got.status == "accepted" and got.resent
    assert len(seen) == 2 and seen[0] != seen[1]


def test_a_resend_leaves_the_next_heartbeat_its_turn() -> None:
    """Of two front doors, one cannot reach the owner. Every other heartbeat begins
    with the one that can, and needs no resend."""
    first, second = "10.0.0.1:8080", "10.0.0.2:8080"
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.netloc.decode())
        return httpx.Response(200, json=RETRY if seen[-1] == first else ACCEPT)

    client = fd.FrontDoorClient(
        lambda _budget: (first, second), timeout_seconds=HANG_GUARD_SECONDS,
        clock=lambda: STARTED, transport=httpx.MockTransport(handle), sleep=lambda _s: None,
    )
    got = [client.heartbeat(envelope="e", seq=seq, digest=b"\x00" * 32, usage=1, running=1, basis=None)
           for seq in range(2, 6)]
    assert [(answer.status, answer.resent) for answer in got] == [("accepted", True), ("accepted", False)] * 2
    assert seen == [first, second, second] * 2


def test_an_unanswered_resend_raises_as_any_unanswered_heartbeat() -> None:
    calls = [0]

    def handle(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] == 1:
            return httpx.Response(200, json=RETRY)
        raise httpx.ConnectError("down", request=request)

    client = fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=HANG_GUARD_SECONDS, clock=lambda: STARTED,
        transport=httpx.MockTransport(handle), sleep=lambda _s: None,
    )
    with pytest.raises(fd.FrontDoorUnavailable):
        client.heartbeat(envelope="e", seq=2, digest=b"\x00" * 32, usage=1, running=1, basis=None)
    assert calls[0] == 2


def test_a_resend_is_logged_with_its_answer(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    _db, private, boot = _store(leased=True)
    _use(monkeypatch, _client(_Door(RETRY, ACCEPT)))
    with caplog.at_level("WARNING", logger="trusted_router.fastpath"):
        _beat(private, boot, _raw())
    assert f"fastpath heartbeat resent authorization_id={AUTH_ID} seq=1 status=accepted" in caplog.text


@pytest.mark.parametrize(
    ("status", "fixture"),
    [
        ("stale", "rejection_stale_seq.json"),
        ("decided", "rejection_already_terminal.json"),
        ("deadline_passed", "rejection_already_terminal.json"),
        ("rejected", "rejection_out_of_cohort.json"),
        ("invalid", "rejection_out_of_cohort.json"),
    ],
)
def test_each_refusal_is_todays_rejection_with_a_reason_the_enclave_knows(
    monkeypatch: pytest.MonkeyPatch, status: str, fixture: str,
) -> None:
    _db, private, boot = _store(leased=True)
    _use(monkeypatch, _client(_Door({"Status": status})))
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw())
    assert raised.value.status_code == 409
    assert raised.value.detail == _json(fixture)


@pytest.mark.parametrize(
    "answer",
    [
        {"Status": "retry"},
        {"Status": "busy"},
        {"Status": "accepted"},
        {"Status": "accepted", "Deadline": "not a time"},
        {"Deadline": DEADLINE},
        {"Status": ""},
    ],
)
def test_retry_an_unknown_status_or_a_malformed_answer_is_503_with_retry_after(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any],
) -> None:
    _db, private, boot = _store(leased=True)
    _use(monkeypatch, _client(_Door(answer)))
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw())
    assert raised.value.status_code == 503
    assert raised.value.headers == {"Retry-After": "1"}


def test_no_front_door_client_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    _db, private, boot = _store(leased=True)
    _use(monkeypatch, None)
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw())
    assert raised.value.status_code == 503


def test_a_basis_that_cannot_be_built_after_the_row_committed_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """The row's transaction has committed by the time the basis is built:
    a failure there answers 503 with Retry-After, which the enclave retries
    as a replay, never a 500, and sends nothing to the front door."""
    db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))

    def broken(*_args: Any, **_kwargs: Any) -> bytes:
        raise ValueError("a price entry that does not encode")

    monkeypatch.setattr(fh, "basis", broken)
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw())
    assert raised.value.status_code == 503 and raised.value.headers == {"Retry-After": "1"}
    assert door.seen == []
    assert db.gateway_authorizations[AUTH_ID]["heartbeat_seq"] == 1


def test_a_front_door_slower_than_the_budget_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    _db, private, boot = _store(leased=True)
    entered, release = threading.Event(), threading.Event()
    clock = [STARTED]
    waits: list[float | None] = []
    joins: list[float | None] = []

    def advance(seconds: float) -> None:
        clock[0] += seconds

    def block(_n: int, _req: httpx.Request) -> None:
        entered.set()
        assert release.wait(HANG_GUARD_SECONDS)

    def expire(event: threading.Event, timeout: float | None) -> bool:
        waits.append(timeout)
        assert entered.wait(HANG_GUARD_SECONDS)
        if timeout is not None and timeout < 0.5:
            advance(timeout)
            return False
        release.set()
        return threading.Event.wait(event, HANG_GUARD_SECONDS)

    events = _patch_events(monkeypatch, expire, joins)
    _sleeps_take(monkeypatch, advance)
    door = _Door(ACCEPT, on_call=block)
    _use(monkeypatch, _client(door, timeout=0.05, clock=lambda: clock[0], sleep=advance))
    try:
        with pytest.raises(HTTPException) as raised:
            _beat(private, boot, _raw())
        assert raised.value.status_code == 503
        assert not release.is_set()
        assert waits == [pytest.approx(0.05)] and joins == []
        assert clock[0] - STARTED == pytest.approx(0.05)
    finally:
        release.set()
        for event in events:
            assert threading.Event.wait(event, HANG_GUARD_SECONDS)


def test_with_every_heartbeat_permit_held_a_heartbeat_is_503_and_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    client = _client(door)
    _use(monkeypatch, client)
    for _ in range(fd.HEARTBEAT_WORKERS):
        assert client._heartbeat_permits.acquire(blocking=False)
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw())
    assert raised.value.status_code == 503
    assert door.seen == []


def test_the_two_permit_pools_are_apart() -> None:
    """Authorizes cannot starve heartbeats, nor heartbeats authorizes."""
    door = _Door({"Status": "admitted", "Envelope": "e", "EndOfLife": DEADLINE})
    client = _client(door)
    for _ in range(fd.HEARTBEAT_WORKERS):
        assert client._heartbeat_permits.acquire(blocking=False)
    assert client.authorize(workspace_id="ws", request="r", estimate=1, stream=True, boot=b"b") is not None
    for _ in range(fd.HEARTBEAT_WORKERS):
        client._heartbeat_permits.release()
    for _ in range(fd.WORKERS):
        assert client._permits.acquire(blocking=False)
    door.answers = [ACCEPT]
    got = client.heartbeat(envelope="e", seq=2, digest=b"\x00" * 32, usage=1, running=1, basis=None)
    assert got.status == "accepted"
    assert client._heartbeat_permits.acquire(blocking=False)


def test_a_rejected_transaction_never_reaches_the_front_door(monkeypatch: pytest.MonkeyPatch) -> None:
    db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    _beat(private, boot, _raw(1, output_tokens=20))
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw(2, output_tokens=10))
    assert raised.value.detail == _json("rejection_usage_regression.json")
    assert len(door.seen) == 1
    assert db.gateway_authorizations[AUTH_ID]["heartbeat_seq"] == 1


def test_the_kill_switch_answers_before_the_row_or_the_front_door(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    raw = _raw()
    body = GatewayHeartbeatRequest.model_validate_json(raw)
    settings = Settings(environment="test", stage_d_heartbeat_enabled=False)
    with pytest.raises(HTTPException) as raised:
        asyncio.run(gateway.heartbeat_gateway(_request(_boot_auth_header(private, boot, raw)), body, settings))
    assert raised.value.status_code == 503
    assert door.seen == []
    assert db.gateway_authorizations[AUTH_ID]["heartbeat_seq"] == 0


def test_a_row_without_an_envelope_is_todays_path_byte_for_byte(monkeypatch: pytest.MonkeyPatch) -> None:
    """No front door is asked, and the answer is the transaction's own, the
    same bytes the route answered before this change."""
    db, private, boot = _store(leased=False)

    def no_front_door(_settings: Settings) -> fd.FrontDoorClient:
        raise AssertionError("a row without an envelope asked for a front door")

    monkeypatch.setattr(gateway, "_fastpath_front_door", no_front_door)
    answer = _beat(private, boot, _raw())
    expires = db.reservations["reservation"]["expires_at"]
    expected_ms = fh.epoch_millis(expires if expires.tzinfo else expires.replace(tzinfo=UTC))
    assert json.dumps(answer, separators=(",", ":")) == (
        f'{{"accepted":true,"seq":1,"expires_at_ms":{expected_ms},"cap_micro":300,"running_micro":120}}'
    )


# -- the client --------------------------------------------------------------


def test_the_client_reads_an_accepted_answer_with_nanoseconds() -> None:
    client = _client(_Door(ACCEPT))
    got = client.heartbeat(envelope="e", seq=3, digest=b"\x01" * 32, usage=5, running=7, basis=None)
    assert got == fd.HeartbeatAnswer(status="accepted", deadline=datetime(2026, 9, 2, 0, 0, 30, 123456, tzinfo=UTC))
    assert fh.epoch_millis(got.deadline) == DEADLINE_MS


@pytest.mark.parametrize("answer", [{"Status": "accepted"}, {"Status": "accepted", "Deadline": "never"}, {}])
def test_the_client_raises_on_an_answer_it_cannot_read(answer: dict[str, Any]) -> None:
    client = _client(_Door(answer))
    with pytest.raises(fd.FrontDoorUnavailable):
        client.heartbeat(envelope="e", seq=2, digest=b"\x00" * 32, usage=0, running=0, basis=None)


def test_the_client_raises_when_no_front_door_answers() -> None:
    client = fd.FrontDoorClient(
        lambda _budget: (), timeout_seconds=HANG_GUARD_SECONDS, clock=lambda: STARTED,
        transport=_Door(ACCEPT).transport(),
    )
    with pytest.raises(fd.FrontDoorUnavailable):
        client.heartbeat(envelope="e", seq=1, digest=b"\x00" * 32, usage=0, running=0, basis=b"{}")


def test_a_held_heartbeat_permit_comes_back_when_its_call_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call that outlives its budget, on a clock the test moves, keeps its
    permit while it runs and gives it back when it ends."""
    entered, release = threading.Event(), threading.Event()
    now = [STARTED]

    def block(_n: int, _req: httpx.Request) -> None:
        entered.set()
        assert release.wait(HANG_GUARD_SECONDS)

    def expire(event: threading.Event, timeout: float | None) -> bool:
        assert entered.wait(HANG_GUARD_SECONDS)
        if timeout is not None and timeout < 0.2:
            now[0] += timeout
            return False
        release.set()
        return threading.Event.wait(event, HANG_GUARD_SECONDS)

    events = _patch_events(monkeypatch, expire)
    door = _Door(ACCEPT, on_call=block)
    client = _client(door, timeout=0.05, clock=lambda: now[0])
    try:
        with pytest.raises(fd.FrontDoorUnavailable):
            client.heartbeat(envelope="e", seq=1, digest=b"\x00" * 32, usage=0, running=0, basis=None)
        while_held = [client._heartbeat_permits.acquire(blocking=False) for _ in range(fd.HEARTBEAT_WORKERS)]
        for got in while_held:
            if got:
                client._heartbeat_permits.release()
        assert while_held.count(True) == fd.HEARTBEAT_WORKERS - 1
    finally:
        release.set()
        for event in events:
            assert threading.Event.wait(event, HANG_GUARD_SECONDS)
    held = [client._heartbeat_permits.acquire(blocking=False) for _ in range(fd.HEARTBEAT_WORKERS)]
    for got in held:
        if got:
            client._heartbeat_permits.release()
    assert all(held)


# -- the reaper --------------------------------------------------------------


@pytest.mark.parametrize("named", [True, False])
def test_the_reaper_never_books_a_leased_stream(named: bool) -> None:
    """A leased stream whose row has heartbeated is the lease's to reap at
    its snapshot: the reaper books nothing for it, even with snapshot
    booking on, and decides nothing, leaving it to the reconcile that reads
    the lease's disposition (design section 6.4; increment 3). Its scan leaves
    out a row that names its lease; one written without is come to, and left."""
    db, private, boot = _store(leased=True)
    if not named:
        db.gateway_authorizations[AUTH_ID]["lease_id"] = None
    client = _client(_Door(ACCEPT), timeout=60.0)
    original = gateway._fastpath_front_door
    gateway._fastpath_front_door = lambda _settings: client  # type: ignore[assignment]
    try:
        _beat(private, boot, _raw())
    finally:
        gateway._fastpath_front_door = original  # type: ignore[assignment]
    assert db.gateway_authorizations[AUTH_ID]["started_at"] is not None

    result = reap_expired_reservations_result(
        db, _ParamTypes, now=datetime.now(UTC) + timedelta(seconds=301), snapshot_booking_enabled=True,
    )

    assert result.count == 0 and result.leased == (not named)
    assert result.snapshot_bookings == 0
    assert not db.reservations["reservation"]["settled"]
    assert not db.reservations["reservation"].get("actual_micro")
    stored = db.gateway_authorizations[AUTH_ID]
    assert not stored["settled"] and stored.get("finalization_outcome") is None
    assert not db.generation_records


# -- the counts and endpoint an owner keeps for a reap ------------------------


def test_a_heartbeat_sends_its_counts_and_endpoint_only_with_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    for on in (False, True):
        _db, private, boot = _store(leased=True)
        door = _Door(ACCEPT)
        _use(monkeypatch, _client(door))
        _beat(private, boot, _raw(), Settings(environment="test", fastpath_heartbeat_fields=on))
        [body] = door.bodies()
        assert (body.get("Counts"), body.get("Endpoint")) == ((
            {
                "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "input_tokens": 100,
                "output_tokens": 10, "price_tier_input_tokens": 0, "reasoning_tokens": 0,
            },
            "anthropic/test",
        ) if on else (None, None))


@pytest.mark.parametrize(("counts", "endpoint"), [({}, None), (None, "")])
def test_a_client_is_never_given_counts_or_an_endpoint_alone(
    counts: dict[str, int] | None, endpoint: str | None,
) -> None:
    door = _Door(ACCEPT)
    with pytest.raises(ValueError, match="or neither"):
        _client(door).heartbeat(
            envelope="e", seq=1, digest=b"", usage=0, running=0, basis=None, counts=counts, endpoint=endpoint,
        )
    assert door.seen == []


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("leased", [True, False])
@pytest.mark.parametrize(("usage", "fits"), [
    ({"reasoning_tokens": (1 << 63) - 1}, True),
    ({"reasoning_tokens": 1 << 63}, False),
    ({"input_tokens": 1 << 62, "output_tokens": (1 << 62) - 1}, True),
    ({"input_tokens": 1 << 62, "output_tokens": 1 << 62}, False),
    # The prompt of a generation that a reap makes of them.
    ({"input_tokens": 1, "cache_read_input_tokens": (1 << 63) - 2}, True),
    ({"input_tokens": 1, "cache_read_input_tokens": (1 << 63) - 1}, False),
    ({"cache_creation_input_tokens": 1 << 62, "cache_read_input_tokens": 1 << 62}, False),
])
def test_counts_an_owner_could_not_keep_are_refused_before_the_row_is_written(
    monkeypatch: pytest.MonkeyPatch, on: bool, leased: bool, usage: dict[str, int], fits: bool,
) -> None:
    """Whether or not the counts are sent. A stream without a lease has no
    owner, and is as it was."""
    _db, private, boot = _store(leased=leased)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    rows: list[dict[str, int]] = []

    def row(**heartbeat: Any) -> HeartbeatResult:
        rows.append(heartbeat["usage"])
        return HeartbeatResult(accepted=True, seq=1, expires_at_ms=0, cap_micro=300, running_micro=1, replay=False)

    typed = SimpleNamespace(request_record_write_mode="typed", heartbeat_gateway_typed=row)
    monkeypatch.setattr(gateway, "typed_billing_store", lambda _store: typed)
    _forget()
    settings = Settings(environment="test", fastpath_heartbeat_fields=on)
    raw = json.dumps(json.loads(_raw()) | {"usage": usage}).encode()
    if fits or not leased:
        assert _beat(private, boot, raw, settings)["accepted"] is True
        assert len(rows) == 1 and len(door.seen) == int(leased)
        return
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, raw, settings)
    assert raised.value.status_code == 400
    assert not rows and not door.seen
    assert shape_counts.HEARTBEATS.pending() == {"not_taken.bad_usage": 1}


# -- owner rules comparison, Tell and Check (step 9) --------------------------


_COUNTS_10 = {
    "input_tokens": 100,
    "output_tokens": 10,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 0,
    "price_tier_input_tokens": 0,
    "reasoning_tokens": 0,
}


def _rules_settings(*, rules: bool = True, fields: bool = True) -> Settings:
    return Settings(environment="test", fastpath_heartbeat_fields=fields, fastpath_heartbeat_rules=rules)


def test_forward_with_tell_carries_hold_and_owner_rule_reasons() -> None:
    authorization = _authorization(leased=True, boot_kid="boot-a")
    kwargs: dict[str, Any] = {
        "seq": 2,
        "digest": b"\x00" * 32,
        "counts": _COUNTS_10,
        "running": 120,
        "selected_endpoint_id": "anthropic/test",
        "send_fields": True,
        "tell": True,
    }
    accepted = fh.forward(
        _client(_Door({
            "Status": "accepted",
            "Deadline": DEADLINE,
            "Hold": {"Before": 1, "Counts": _COUNTS_10, "Endpoint": "anthropic/test"},
        })),
        authorization,
        **kwargs,
    )
    assert accepted.accepted
    assert accepted.answer is not None and accepted.answer.hold == fd.HeldHold(before=1, counts=_COUNTS_10, endpoint="anthropic/test")

    for status, rule, expected_reason in (
        ("stale", "stale_seq", "stale_seq"),
        ("rejected", "endpoint_mismatch", "endpoint_mismatch"),
        ("rejected", "usage_regression", "usage_regression"),
        ("rejected", None, "out_of_cohort"),
    ):
        hold: dict[str, Any] = {"Before": 1}
        if rule is not None:
            hold["Rule"] = rule
        got = fh.forward(_client(_Door({"Status": status, "Hold": hold})), authorization, **kwargs)
        assert got.reason == expected_reason
        assert got.answer is not None and got.answer.hold == fd.HeldHold(before=1, rule=rule)

    # A rejected answer without Hold falls back to out_of_cohort.
    no_hold = fh.forward(_client(_Door({"Status": "rejected"})), authorization, **kwargs)
    assert no_hold.reason == "out_of_cohort" and no_hold.answer == fd.HeartbeatAnswer(status="rejected", deadline=None)


def test_compare_owner_rules_at_every_edge() -> None:
    accepted_row = HeartbeatResult(
        accepted=True, seq=2, expires_at_ms=1, cap_micro=300, running_micro=120, held_seq=1,
        held_endpoint="anthropic/test",
    )
    replay_row = HeartbeatResult(
        accepted=True, seq=1, expires_at_ms=1, cap_micro=300, running_micro=120, replay=True, held_seq=1,
        held_endpoint="anthropic/test",
    )
    refused_stale = HeartbeatResult(accepted=False, reason="stale_seq", held_seq=2, owner_rule=True)
    refused_ep = HeartbeatResult(accepted=False, reason="endpoint_mismatch", held_seq=1, owner_rule=True)
    refused_reg = HeartbeatResult(accepted=False, reason="usage_regression", held_seq=1, owner_rule=True)
    dt = datetime(2026, 9, 2, 0, 0, 30, tzinfo=UTC)

    # no_verdict: no answer, retry, deadline_passed, or unknown status.
    for row in (accepted_row, refused_reg):
        for ans in (
            None,
            fd.HeartbeatAnswer(status="retry", deadline=None),
            fd.HeartbeatAnswer(status="deadline_passed", deadline=None),
            fd.HeartbeatAnswer(status="busy", deadline=None),
            fd.HeartbeatAnswer(status="", deadline=None),
        ):
            assert fh.compare_owner_rules(row, ans, counts=_COUNTS_10) == "no_verdict"

    # decided: the hold is gone.
    for row in (accepted_row, refused_reg):
        ans = fd.HeartbeatAnswer(status="decided", deadline=None)
        assert fh.compare_owner_rules(row, ans, counts=_COUNTS_10) == "decided"

    # other_sequence: Hold exists and its Before does not match row's held_seq,
    # even when both verdicts would otherwise agree.
    assert fh.compare_owner_rules(
        accepted_row,
        fd.HeartbeatAnswer(status="accepted", deadline=dt, hold=fd.HeldHold(before=0, counts=_COUNTS_10, endpoint="anthropic/test")),
        counts=_COUNTS_10,
    ) == "other_sequence"
    assert fh.compare_owner_rules(
        refused_stale,
        fd.HeartbeatAnswer(status="stale", deadline=None, hold=fd.HeldHold(before=1, rule="stale_seq")),
        counts=_COUNTS_10,
    ) == "other_sequence"
    assert fh.compare_owner_rules(
        HeartbeatResult(accepted=True, held_seq=None),
        fd.HeartbeatAnswer(status="accepted", deadline=dt, hold=fd.HeldHold(before=0, counts=_COUNTS_10, endpoint="anthropic/test")),
        counts=_COUNTS_10,
    ) == "other_sequence"

    # same: both accept with identical counts and endpoint (fresh or replay),
    # or both refuse by the same rule.
    for row in (accepted_row, replay_row):
        assert fh.compare_owner_rules(
            row,
            fd.HeartbeatAnswer(status="accepted", deadline=dt, hold=fd.HeldHold(before=1, counts=_COUNTS_10, endpoint="anthropic/test")),
            counts=_COUNTS_10,
        ) == "same"
    assert fh.compare_owner_rules(
        refused_stale,
        fd.HeartbeatAnswer(status="stale", deadline=None, hold=fd.HeldHold(before=2, rule="stale_seq")),
        counts=_COUNTS_10,
    ) == "same"
    assert fh.compare_owner_rules(
        refused_ep,
        fd.HeartbeatAnswer(status="rejected", deadline=None, hold=fd.HeldHold(before=1, rule="endpoint_mismatch")),
        counts=_COUNTS_10,
    ) == "same"
    assert fh.compare_owner_rules(
        refused_reg,
        fd.HeartbeatAnswer(status="rejected", deadline=None, hold=fd.HeldHold(before=1, rule="usage_regression")),
        counts=_COUNTS_10,
    ) == "same"

    # differs: anything else.
    different_counts = {**_COUNTS_10, "output_tokens": 11}
    for row, ans in (
        # Both accept, but owner kept no counts/endpoint, different count, different endpoint, or no Hold.
        (accepted_row, fd.HeartbeatAnswer(status="accepted", deadline=dt, hold=fd.HeldHold(before=1))),
        (accepted_row, fd.HeartbeatAnswer(status="accepted", deadline=dt, hold=fd.HeldHold(before=1, counts=different_counts, endpoint="anthropic/test"))),
        (accepted_row, fd.HeartbeatAnswer(status="accepted", deadline=dt, hold=fd.HeldHold(before=1, counts=_COUNTS_10, endpoint="anthropic/other"))),
        (accepted_row, fd.HeartbeatAnswer(status="accepted", deadline=dt, hold=None)),
        # Row accepted, owner refused or answered invalid.
        (accepted_row, fd.HeartbeatAnswer(status="stale", deadline=None, hold=fd.HeldHold(before=1, rule="stale_seq"))),
        (accepted_row, fd.HeartbeatAnswer(status="rejected", deadline=None, hold=fd.HeldHold(before=1, rule="usage_regression"))),
        (accepted_row, fd.HeartbeatAnswer(status="rejected", deadline=None, hold=fd.HeldHold(before=1))),
        (accepted_row, fd.HeartbeatAnswer(status="rejected", deadline=None, hold=None)),
        (accepted_row, fd.HeartbeatAnswer(status="invalid", deadline=None, hold=None)),
        # Row refused by owner rule, owner accepted, chose another rule, gave no rule, gave wrong status, or answered invalid.
        (refused_reg, fd.HeartbeatAnswer(status="accepted", deadline=None, hold=fd.HeldHold(before=1))),
        (refused_reg, fd.HeartbeatAnswer(status="rejected", deadline=None, hold=fd.HeldHold(before=1, rule="endpoint_mismatch"))),
        (refused_reg, fd.HeartbeatAnswer(status="rejected", deadline=None, hold=fd.HeldHold(before=1))),
        (refused_reg, fd.HeartbeatAnswer(status="rejected", deadline=None, hold=None)),
        (refused_reg, fd.HeartbeatAnswer(status="invalid", deadline=None, hold=None)),
    ):
        assert fh.compare_owner_rules(row, ans, counts=_COUNTS_10) == "differs", (row, ans)


def test_route_with_rules_off_sends_exact_same_bytes_and_counts_nothing_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    _forget()
    off = _rules_settings(rules=False, fields=True)

    raw1 = _raw(1, output_tokens=20)
    assert _beat(private, boot, raw1, off)["accepted"] is True
    counts_20 = {**_COUNTS_10, "output_tokens": 20}
    digest = hashlib.sha256(_canonical(raw1)).digest()
    expected = json.dumps({
        "Envelope": ENVELOPE,
        "GatewaySeq": 1,
        "Hash": base64.b64encode(digest).decode(),
        "Usage": 120,
        "Running": 140,
        "Basis": base64.b64encode(EXPECTED_BASIS).decode(),
        "Counts": counts_20,
        "Endpoint": "anthropic/test",
    }, separators=(",", ":")).encode()
    assert door.seen == [("/v1/heartbeat", expected)]
    assert shape_counts.HEARTBEATS.pending() == {"leased.accepted": 1}

    # A row refusal sends nothing new and adds no owner_rules count when off.
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw(2, output_tokens=10), off)
    assert raised.value.status_code == 409 and raised.value.detail == _json("rejection_usage_regression.json")
    assert len(door.seen) == 1
    assert shape_counts.HEARTBEATS.pending() == {"leased.accepted": 1, "refused.python.usage_regression": 1}
    assert shape_counts.HEARTBEAT_RULES.totals() == {}


def test_route_with_rules_on_sends_tell_counts_and_logs_verdicts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    on = _rules_settings(rules=True, fields=True)
    _db, private, boot = _store(leased=True)
    door = _Door(
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": _COUNTS_10, "Endpoint": "anthropic/test"}},
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 1, "Counts": _COUNTS_10, "Endpoint": "anthropic/test"}},
    )
    _use(monkeypatch, _client(door))
    _forget()
    with caplog.at_level("WARNING", logger="trusted_router.fastpath"):
        assert _beat(private, boot, _raw(1), on)["expires_at_ms"] == DEADLINE_MS
        assert _beat(private, boot, _raw(1), on)["expires_at_ms"] == DEADLINE_MS
    assert len(door.seen) == 2
    assert all(body.get("Tell") is True and "Check" not in body for body in door.bodies())
    assert _ends() == ["same"] * 2
    assert shape_counts.HEARTBEATS.pending() == {"leased.accepted": 1, "leased.replay": 1}
    assert not caplog.records

    # Accepted by row, owner keeps different counts: logs error with no counts, endpoints or customer ids.
    _db, private, boot = _store(leased=True)
    wrong_counts = {**_COUNTS_10, "output_tokens": 99}
    _use(monkeypatch, _client(_Door({
        "Status": "accepted",
        "Deadline": DEADLINE,
        "Hold": {"Before": 0, "Counts": wrong_counts, "Endpoint": "anthropic/test"},
    })))
    _forget()
    caplog.clear()
    with caplog.at_level("WARNING", logger="trusted_router.fastpath"):
        assert _beat(private, boot, _raw(1), on)["accepted"] is True
    assert _ends() == ["differs"]
    assert shape_counts.HEARTBEATS.pending() == {"leased.accepted": 1}
    (err,) = [rec for rec in caplog.records if rec.levelname == "ERROR"]
    assert err.getMessage() == (
        f"fastpath.heartbeat_rules_differ authorization_id={AUTH_ID} seq=1 "
        "row_before=0 owner_before=0 row=accepted owner=accepted"
    )
    for forbidden in ("anthropic/test", "output_tokens", "workspace", "key", "99"):
        assert forbidden not in err.getMessage()

    # A hold that cannot be read ends no stream: the owner's deadline stands.
    _db, private, boot = _store(leased=True)
    _use(monkeypatch, _client(_Door({"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": "0"}})))
    _forget()
    assert _beat(private, boot, _raw(1), on)["expires_at_ms"] == DEADLINE_MS
    assert _ends() == ["differs"]
    assert shape_counts.HEARTBEATS.pending() == {"leased.accepted": 1}

    # Accepted by row, owner refuses by a rule: tells enclave that rule and logs differs.
    for rule, fixture in (
        ("endpoint_mismatch", "rejection_endpoint_mismatch.json"),
        ("usage_regression", "rejection_usage_regression.json"),
    ):
        _db, private, boot = _store(leased=True)
        _use(monkeypatch, _client(_Door({"Status": "rejected", "Hold": {"Before": 0, "Rule": rule}})))
        _forget()
        caplog.clear()
        with caplog.at_level("WARNING", logger="trusted_router.fastpath"), pytest.raises(HTTPException) as raised:
            _beat(private, boot, _raw(1), on)
        assert raised.value.status_code == 409 and raised.value.detail == _json(fixture)
        assert _ends() == ["differs"]
        assert shape_counts.HEARTBEATS.pending() == {f"refused.owner.{rule}": 1}
        differ_lines = [rec.getMessage() for rec in caplog.records if "heartbeat_rules_differ" in rec.getMessage()]
        assert differ_lines == [
            f"fastpath.heartbeat_rules_differ authorization_id={AUTH_ID} seq=1 "
            f"row_before=0 owner_before=0 row=accepted owner={rule}"
        ]

    # Apart verdicts: no_verdict, decided and other_sequence are counted and are no differences.
    for answer, expected_why, expected_status in (
        (RETRY, "no_verdict", 503),
        ({"Status": "deadline_passed"}, "no_verdict", 409),
        ({"Status": "decided"}, "decided", 409),
        ({"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 2, "Counts": _COUNTS_10, "Endpoint": "anthropic/test"}},
         "other_sequence", 200),
    ):
        _db, private, boot = _store(leased=True)
        _use(monkeypatch, _client(_Door(answer)))
        _forget()
        caplog.clear()
        with caplog.at_level("INFO", logger="trusted_router"):
            if expected_status == 200:
                assert _beat(private, boot, _raw(1), on)["accepted"] is True
            else:
                with pytest.raises(HTTPException) as raised:
                    _beat(private, boot, _raw(1), on)
                assert raised.value.status_code == expected_status
        assert _ends() == [expected_why] and "heartbeat_rules_differ" not in caplog.text
        assert _apart(caplog) == [
            f"fastpath.heartbeat_rules_apart process={shape_counts.PROCESS} end={expected_why} number=1 "
            f"authorization_id={AUTH_ID} seq=1"
        ]


def test_route_with_rules_on_sends_one_check_for_each_owner_rule_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    on = _rules_settings(rules=True, fields=True)
    counts_20 = {**_COUNTS_10, "output_tokens": 20}

    # 1. stale_seq (seq < held) and stale_seq (same seq, different hash).
    _db, private, boot = _store(leased=True)
    door = _Door(
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": _COUNTS_10, "Endpoint": "anthropic/test"}},
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 1, "Counts": counts_20, "Endpoint": "anthropic/test"}},
        {"Status": "stale", "Hold": {"Before": 2, "Rule": "stale_seq"}},
        {"Status": "stale", "Hold": {"Before": 2, "Rule": "stale_seq"}},
    )
    _use(monkeypatch, _client(door))
    _beat(private, boot, _raw(1, output_tokens=10), on)
    _beat(private, boot, _raw(2, output_tokens=20), on)
    _forget()
    with pytest.raises(HTTPException) as stale_low:
        _beat(private, boot, _raw(1, output_tokens=10), on)
    assert stale_low.value.status_code == 409 and stale_low.value.detail == _json("rejection_stale_seq.json")
    assert len(door.seen) == 3
    check_low = door.bodies()[2]
    assert check_low["Check"] is True and check_low["Running"] == 0 and "Basis" not in check_low and "Tell" not in check_low
    assert check_low["GatewaySeq"] == 1 and check_low["Counts"] == _COUNTS_10 and check_low["Endpoint"] == "anthropic/test"
    assert _ends() == ["same"]
    assert shape_counts.HEARTBEATS.pending() == {"refused.python.stale_seq": 1}

    _forget()
    with pytest.raises(HTTPException) as stale_hash:
        _beat(private, boot, _raw(2, output_tokens=25), on)
    assert stale_hash.value.status_code == 409 and stale_hash.value.detail == _json("rejection_stale_seq.json")
    assert len(door.seen) == 4 and door.bodies()[3]["Check"] is True and door.bodies()[3]["Running"] == 0
    assert _ends() == ["same"]
    assert shape_counts.HEARTBEATS.pending() == {"refused.python.stale_seq": 1}

    # 2. endpoint_mismatch (first heartbeat not seq 1), with owner disagreeing (accepted with no deadline).
    _db, private, boot = _store(leased=True)
    door_ep1 = _Door({"Status": "accepted", "Hold": {"Before": 0}})
    _use(monkeypatch, _client(door_ep1))
    _forget()
    caplog.clear()
    with caplog.at_level("WARNING", logger="trusted_router.fastpath"), pytest.raises(HTTPException) as ep1:
        _beat(private, boot, _raw(2, output_tokens=10), on)
    assert ep1.value.status_code == 409 and ep1.value.detail == _json("rejection_endpoint_mismatch.json")
    assert len(door_ep1.seen) == 1 and door_ep1.bodies()[0]["Check"] is True and door_ep1.bodies()[0]["Running"] == 0
    assert _ends() == ["differs"]
    assert shape_counts.HEARTBEATS.pending() == {"refused.python.endpoint_mismatch": 1}
    (err,) = [rec for rec in caplog.records if rec.levelname == "ERROR"]
    assert err.getMessage() == (
        f"fastpath.heartbeat_rules_differ authorization_id={AUTH_ID} seq=2 "
        "row_before=0 owner_before=0 row=endpoint_mismatch owner=accepted"
    )

    # 3. endpoint_mismatch (later heartbeat with different endpoint).
    _db, private, boot = _store(leased=True)
    door_ep2 = _Door(
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": _COUNTS_10, "Endpoint": "anthropic/test"}},
        {"Status": "rejected", "Hold": {"Before": 1, "Rule": "endpoint_mismatch"}},
    )
    _use(monkeypatch, _client(door_ep2))
    _beat(private, boot, _raw(1), on)
    _forget()
    other_ep_raw = json.dumps(json.loads(_raw(2)) | {"selected_endpoint_id": "anthropic/other"}).encode()
    with pytest.raises(HTTPException) as ep2:
        _beat(private, boot, other_ep_raw, on)
    assert ep2.value.status_code == 409 and ep2.value.detail == _json("rejection_endpoint_mismatch.json")
    assert len(door_ep2.seen) == 2 and door_ep2.bodies()[1]["Check"] is True
    assert _ends() == ["same"]
    assert shape_counts.HEARTBEATS.pending() == {"refused.python.endpoint_mismatch": 1}

    # 4. usage_regression.
    _db, private, boot = _store(leased=True)
    door_reg = _Door(
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": counts_20, "Endpoint": "anthropic/test"}},
        {"Status": "rejected", "Hold": {"Before": 1, "Rule": "usage_regression"}},
    )
    _use(monkeypatch, _client(door_reg))
    _beat(private, boot, _raw(1, output_tokens=20), on)
    _forget()
    with pytest.raises(HTTPException) as reg:
        _beat(private, boot, _raw(2, output_tokens=10), on)
    assert reg.value.status_code == 409 and reg.value.detail == _json("rejection_usage_regression.json")
    assert len(door_reg.seen) == 2 and door_reg.bodies()[1]["Check"] is True and door_reg.bodies()[1]["Running"] == 0
    assert _ends() == ["same"]
    assert shape_counts.HEARTBEATS.pending() == {"refused.python.usage_regression": 1}


@pytest.mark.parametrize(
    "case",
    ["missing_client", "lookup_raises", "client_raises", "bad_json", "malformed_hold", "unknown_status", "retry"],
)
def test_route_check_raises_todays_refusal_when_client_fails_answers_nonsense_or_is_missing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str,
) -> None:
    on = _rules_settings(rules=True, fields=True)
    counts_20 = {**_COUNTS_10, "output_tokens": 20}
    _db, private, boot = _store(leased=True)
    seed_door = _Door({
        "Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": counts_20, "Endpoint": "anthropic/test"},
    })
    _use(monkeypatch, _client(seed_door))
    _beat(private, boot, _raw(1, output_tokens=20), on)

    check_calls = [0]
    asked: list[dict[str, Any]] = []
    if case == "missing_client":
        _use(monkeypatch, None)
    elif case == "lookup_raises":
        def broken_lookup(_settings: Settings) -> fd.FrontDoorClient:
            raise RuntimeError("front door lookup failed")

        monkeypatch.setattr(gateway, "_fastpath_checks", broken_lookup)
    elif case == "client_raises":
        class _RaisingClient:
            names_every_row = False

            def check_heartbeat(self, **_kwargs: Any) -> fd.HeartbeatAnswer:
                check_calls[0] += 1
                raise RuntimeError("unexpected client failure")

        _use(monkeypatch, _RaisingClient())  # type: ignore[arg-type]
    else:
        def handle(request: httpx.Request) -> httpx.Response:
            check_calls[0] += 1
            asked.append(json.loads(request.content))
            if case == "bad_json":
                return httpx.Response(200, content=b"not json")
            if case == "malformed_hold":
                return httpx.Response(200, json={"Status": "rejected", "Hold": "wrong"})
            if case == "unknown_status":
                return httpx.Response(200, json={"Status": "nonsense"})
            return httpx.Response(200, json=RETRY)

        _use(
            monkeypatch,
            fd.FrontDoorClient(
                lambda _budget: (DOOR,),
                timeout_seconds=HANG_GUARD_SECONDS,
                clock=lambda: STARTED,
                transport=httpx.MockTransport(handle),
            ),
        )

    _forget()
    caplog.clear()
    with caplog.at_level("INFO", logger="trusted_router"), pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw(2, output_tokens=10), on)
    assert raised.value.status_code == 409
    assert raised.value.detail == _json("rejection_usage_regression.json")
    word = "differs" if case == "malformed_hold" else "no_verdict"
    assert _ends() == [word]
    assert shape_counts.HEARTBEATS.pending() == {"refused.python.usage_regression": 1}
    said = [m for m in (rec.getMessage() for rec in caplog.records) if "heartbeat_rules_differ" in m]
    assert said == ([] if word == "no_verdict" else [
        f"fastpath.heartbeat_rules_differ authorization_id={AUTH_ID} seq=2 "
        "row_before=1 owner_before=unsaid row=usage_regression owner=rejected"
    ])
    if case not in {"missing_client", "lookup_raises"}:
        assert check_calls[0] == 1
    # Here, and not where the client would take it for a failure of its own.
    for body in asked:
        assert body["Check"] is True and body["Running"] == 0 and "Basis" not in body
    assert len(asked) == (0 if case in {"missing_client", "lookup_raises", "client_raises"} else 1)


def test_route_with_rules_on_asks_nobody_on_pricing_or_budget_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    on = _rules_settings(rules=True, fields=True)
    # 1. Pricing endpoint_mismatch (seq 1 with an endpoint absent from pricing_snapshot).
    _db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    _forget()
    unpriced = json.dumps(json.loads(_raw(1)) | {"selected_endpoint_id": "anthropic/unpriced"}).encode()
    with pytest.raises(HTTPException) as pricing_err:
        _beat(private, boot, unpriced, on)
    assert pricing_err.value.status_code == 409 and pricing_err.value.detail == _json("rejection_endpoint_mismatch.json")
    assert door.seen == []
    assert shape_counts.HEARTBEATS.pending() == {"refused.python.endpoint_mismatch": 1}

    # 2. Token budget usage_exceeds_cap.
    _db, private, boot = _store(leased=True)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    _forget()
    with pytest.raises(HTTPException) as token_err:
        _beat(private, boot, _raw(1, output_tokens=101), on)
    assert token_err.value.status_code == 409 and token_err.value.detail == _json("rejection_usage_exceeds_cap.json")
    assert door.seen == []
    assert shape_counts.HEARTBEATS.pending() == {"refused.python.usage_exceeds_cap": 1}

    # 3. Monetary ceiling usage_exceeds_cap.
    db, private, boot = _store(leased=True)
    stored = db.gateway_authorizations[AUTH_ID]
    stored["estimated_microdollars"] = 10
    stored["payload"] = json.dumps({**json.loads(stored["payload"]), "estimated_microdollars": 10})
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    _forget()
    with pytest.raises(HTTPException) as money_err:
        _beat(private, boot, _raw(1, output_tokens=10), on)
    assert money_err.value.status_code == 409 and money_err.value.detail == _json("rejection_usage_exceeds_cap.json")
    assert door.seen == []
    assert shape_counts.HEARTBEATS.pending() == {"refused.python.usage_exceeds_cap": 1}


def test_route_with_rules_on_asks_nobody_for_an_unleased_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    on = _rules_settings(rules=True, fields=True)
    _db, private, boot = _store(leased=False)

    asked: list[str] = []
    for name in ("_fastpath_front_door", "_fastpath_checks"):
        monkeypatch.setattr(gateway, name, lambda _settings, name=name: asked.append(name))
    _forget()
    assert _beat(private, boot, _raw(1, output_tokens=20), on)["accepted"] is True
    with pytest.raises(HTTPException) as raised:
        _beat(private, boot, _raw(2, output_tokens=10), on)
    assert raised.value.status_code == 409 and raised.value.detail == _json("rejection_usage_regression.json")
    assert asked == []
    assert shape_counts.HEARTBEATS.pending() == {"accepted": 1, "refused.python.usage_regression": 1}


def test_route_with_rules_on_reads_no_row_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A check's client reads the membership, as the other one does, once in
    FRONT_DOORS_TTL_SECONDS; that read is stood in for here."""
    counts_20 = {**_COUNTS_10, "output_tokens": 20}

    def measure(on: bool) -> tuple[int, int]:
        db, private, boot = _store(leased=True)
        sql_calls = [0]
        real_snapshot = db.snapshot
        real_txn = db.run_in_transaction

        class _CountingRead:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __enter__(self) -> _CountingRead:
                self._inner.__enter__()
                return self

            def __exit__(self, *args: Any) -> Any:
                return self._inner.__exit__(*args)

            def execute_sql(self, *args: Any, **kwargs: Any) -> Any:
                sql_calls[0] += 1
                return self._inner.execute_sql(*args, **kwargs)

            def execute_update(self, *args: Any, **kwargs: Any) -> Any:
                return self._inner.execute_update(*args, **kwargs)

        db.snapshot = lambda *a, **kw: _CountingRead(real_snapshot(*a, **kw))  # type: ignore[method-assign]
        db.run_in_transaction = lambda fn, *a, **kw: real_txn(lambda txn: fn(_CountingRead(txn)), *a, **kw)  # type: ignore[method-assign]
        door = _Door(
            {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": counts_20, "Endpoint": "anthropic/test"}},
            {"Status": "rejected", "Hold": {"Before": 1, "Rule": "usage_regression"}},
        )
        _use(monkeypatch, _client(door))
        settings = _rules_settings(rules=on, fields=True)
        _beat(private, boot, _raw(1, output_tokens=20), settings)
        accepted_reads = sql_calls[0]
        sql_calls[0] = 0
        with pytest.raises(HTTPException):
            _beat(private, boot, _raw(2, output_tokens=10), settings)
        return (accepted_reads, sql_calls[0])

    assert measure(True) == measure(False)


def _route(private: Any, boot: Any, raw: bytes, settings: Settings) -> dict[str, Any]:
    """The whole route, as the gateway's request reaches it."""
    import asyncio

    request = _request(_boot_auth_header(private, boot, raw))

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": raw, "more_body": False}

    request._receive = receive
    return asyncio.run(gateway.heartbeat_gateway(request, GatewayHeartbeatRequest.model_validate_json(raw), settings))


@pytest.mark.parametrize("case, end", [
    ("same", "same"),
    ("no owner", "no_verdict"),
    ("the token budget", "not_asked"),
    ("no lease", "not_leased"),
    ("an unknown authorization", "not_taken"),
    ("another boot", "not_taken"),
    ("the kill switch", "not_taken"),
    ("a store that keeps no typed rows", "not_taken"),
    ("a start that is no time", "not_taken"),
    ("a count too great", "not_taken"),
    ("a row that cannot be read", "failed"),
    ("a defect in the read of the row", "failed"),
    ("a defect in the read of the boot", "failed"),
    ("a defect in the transaction", "failed"),
    ("a defect in the transaction of one with no lease", "not_leased"),
    ("another boot and no lease", "not_leased"),
])
def test_each_heartbeat_is_counted_as_it_arrives_and_by_what_it_comes_to(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str, end: str,
) -> None:
    on = _rules_settings(rules=True, fields=True)
    db, private, boot = _store(leased="no lease" not in case)
    kept = {"Before": 0, "Counts": _COUNTS_10, "Endpoint": "anthropic/test"}
    _use(monkeypatch, None if case == "no owner" else _client(_Door({"Status": "accepted", "Deadline": DEADLINE, "Hold": kept})))
    raw, signer = _raw(1), private

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("a defect")

    if case == "the token budget":
        raw = _raw(1, output_tokens=101)
    elif case == "an unknown authorization":
        raw = json.dumps(json.loads(raw) | {"authorization_id": "gwa-none"}).encode()
    elif case.startswith("another boot"):
        signer = _boot("boot-b", "sha256:" + "bb" * 32)[0]
    elif case == "the kill switch":
        on = on.model_copy(update={"stage_d_heartbeat_enabled": False})
    elif case == "a store that keeps no typed rows":
        monkeypatch.setattr(gateway.STORE.target, "request_record_write_mode", "legacy")
    elif case == "a start that is no time":
        raw = json.dumps(json.loads(raw) | {"started_at_ms": 10**17}).encode()
    elif case == "a count too great":
        raw = _raw(1, output_tokens=1 << 63)
    elif case == "a row that cannot be read":
        db.gateway_authorizations[AUTH_ID]["lease_mark"] = "settle"
    elif case == "a defect in the read of the row":
        monkeypatch.setattr(gateway.STORE.target, "get_gateway_authorization", broken)
    elif case == "a defect in the read of the boot":
        monkeypatch.setattr(gateway.STORE.target, "get_gateway_boot", broken)
    elif case.startswith("a defect in the transaction"):
        monkeypatch.setattr("trusted_router.storage_gcp_stage_d.heartbeat_gateway_atomic", broken)

    with caplog.at_level("INFO", logger="trusted_router"), contextlib.suppress(HTTPException, RuntimeError):
        _route(signer, boot, raw, on)

    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, end: 1}
    said = _apart(caplog)
    assert said == ([
        f"fastpath.heartbeat_rules_apart process={shape_counts.PROCESS} end={end} number=1 "
        f"authorization_id={AUTH_ID} seq=1"
    ] if end in {"no_verdict", "not_asked"} else [])
    for private_word in ("anthropic/test", "workspace", "output_tokens"):
        assert private_word not in "".join(said)


def test_a_heartbeat_counts_once_and_not_while_the_rules_are_off(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO", logger="trusted_router"):
        with shape_counts.heartbeat_compared(on=True) as first, shape_counts.heartbeat_compared(on=False) as off:
            assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1}
            fh.ended(first, "not_asked", "gwa-a", seq=4)
            fh.ended(first, "not_asked", "gwa-a", seq=4)
            assert off.came_to("same") == 0
        with shape_counts.heartbeat_compared(on=True) as second:
            fh.ended(second, "not_asked", "gwa-b", seq=5)
        with shape_counts.heartbeat_compared(on=True) as third:
            assert third.came_to("gwa-c") == 1
    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 3, "not_asked": 2, "failed": 1}
    assert [m.split()[3:5] for m in _apart(caplog)] == [["number=1", "authorization_id=gwa-a"], ["number=2", "authorization_id=gwa-b"]]


class _BothAtOnce:
    """A lock that neither of two callers has before both have come for it."""

    def __init__(self) -> None:
        self._lock, self._both, self.came = threading.Lock(), threading.Barrier(2), 0

    def __enter__(self) -> None:
        self._both.wait(HANG_GUARD_SECONDS)
        self._lock.acquire()
        self.came += 1

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()


def test_a_heartbeat_whose_caller_goes_as_its_end_is_said_has_one_end() -> None:
    """The route says `failed` of one whose caller has gone, while its thread may
    be saying what it came to. Neither has looked whether it has an end by the
    time that both are there to say one."""
    one = shape_counts.Compared(on=True)
    one._lock = both = _BothAtOnce()  # type: ignore[assignment]
    numbers: dict[str, int] = {}

    def say(word: str) -> None:
        numbers[word] = one.came_to(word)

    callers = [threading.Thread(target=say, args=(word,)) for word in ("same", "failed")]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(HANG_GUARD_SECONDS)
        assert not caller.is_alive()
    assert both.came == 2  # each took the lock, and neither before the other was there
    assert sorted(numbers.values()) == [0, 1] and numbers[one.end] == 1
    assert shape_counts.HEARTBEAT_RULES.totals() == {one.end: 1}


@pytest.mark.parametrize("seq, status, end", [(1, 200, "differs"), (2, 409, "no_verdict")])
def test_lines_that_cannot_be_written_change_no_answer_and_no_count(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, seq: int, status: int, end: str,
) -> None:
    """An owner that says nothing of what it holds is told of by an error line, and a
    check that fails by a warning and, as one counted apart, by another. None is written."""
    lost: list[str] = []

    class Full(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lost.append(str(record.msg).split()[0])
            raise ValueError("I/O operation on closed file")

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("a defect")

    _, private, boot = _store(leased=True)
    _use(monkeypatch, _client(_Door(ACCEPT)))
    monkeypatch.setattr(fd.FrontDoorClient, "check_heartbeat", broken)
    full = Full("INFO")
    with caplog.at_level("INFO", logger="trusted_router"):
        fh.logger.addHandler(full)
        try:
            answer = _route(private, boot, _raw(seq), _rules_settings(rules=True, fields=True))
            said = 200, answer["expires_at_ms"]
        except HTTPException as refused:
            said = refused.status_code, None
        finally:
            fh.logger.removeHandler(full)
    assert said == (status, DEADLINE_MS if status == 200 else None)
    assert lost == (["fastpath.heartbeat_rules_differ"] if status == 200 else ["fastpath", "fastpath.heartbeat_rules_apart"])
    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, end: 1}


def test_a_heartbeat_that_the_owner_missed_is_compared_again_after_its_replay(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _, private, boot = _store(leased=True)
    first, second = ({**_COUNTS_10, "output_tokens": n} for n in (10, 20))
    door = _Door(
        RETRY, RETRY,
        {**ACCEPT, "Hold": {"Before": 0, "Counts": first, "Endpoint": "anthropic/test"}},
        {**ACCEPT, "Hold": {"Before": 1, "Counts": second, "Endpoint": "anthropic/test"}},
    )
    _use(monkeypatch, _client(door))
    on = _rules_settings(rules=True, fields=True)
    with caplog.at_level("INFO", logger="trusted_router"):
        with pytest.raises(HTTPException):
            _route(private, boot, _raw(1), on)
        _route(private, boot, _raw(1), on)
        _route(private, boot, _raw(2, output_tokens=20), on)
    assert _ends() == ["no_verdict", "other_sequence", "same"]
    assert [(m.split()[2], m.split()[-1]) for m in _apart(caplog)] == [("end=no_verdict", "seq=1"), ("end=other_sequence", "seq=1")]


def test_the_two_clients_are_made_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    """The making of the client for checks holds up no heartbeat's."""
    monkeypatch.setattr(gateway, "_fastpath_client", None)
    monkeypatch.setattr(gateway, "_fastpath_check_client", None)
    settings = _rules_settings(rules=True, fields=True)
    held: list[tuple[bool, bool]] = []

    def new(_settings: Settings) -> Any:
        held.append((gateway._fastpath_client_lock.locked(), gateway._fastpath_check_client_lock.locked()))
        return f"client {len(held)}"

    monkeypatch.setattr(gateway, "_new_front_door", new)
    assert [gateway._fastpath_checks(settings) for _ in range(2)] == ["client 1"] * 2
    assert [gateway._fastpath_front_door(settings) for _ in range(2)] == ["client 2"] * 2
    assert held == [(False, True), (True, False)]


def test_checks_that_fail_stop_no_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    """A front door that fails every check is asked the next heartbeat all the same:
    what a check finds is not held against it."""
    counts_20 = {**_COUNTS_10, "output_tokens": 20}
    sent: list[bool] = []

    def door(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append("Check" in body)
        if sent[-1]:
            return httpx.Response(503)
        return httpx.Response(200, json={"Status": "accepted", "Deadline": DEADLINE, "Hold": {
            "Before": body["GatewaySeq"] - 1, "Counts": counts_20, "Endpoint": "anthropic/test",
        }})

    monkeypatch.setattr(gateway, "_fastpath_client", None)
    monkeypatch.setattr(gateway, "_fastpath_check_client", None)
    monkeypatch.setattr(gateway, "_new_front_door", lambda _settings: fd.FrontDoorClient(
        lambda _budget: (DOOR,), timeout_seconds=HANG_GUARD_SECONDS, clock=lambda: STARTED, transport=httpx.MockTransport(door),
    ))
    on = _rules_settings(rules=True, fields=True)
    _db, private, boot = _store(leased=True)
    _beat(private, boot, _raw(1, output_tokens=20), on)
    for _ in range(fd.BREAKER_THRESHOLD + 1):
        with pytest.raises(HTTPException) as raised:
            _beat(private, boot, _raw(2, output_tokens=10), on)
        assert raised.value.status_code == 409
    assert _beat(private, boot, _raw(2, output_tokens=20), on)["accepted"] is True
    assert sent == [False, *[True] * fd.BREAKER_THRESHOLD, False]


def test_an_endpoint_that_the_row_had_before_its_first_heartbeat_is_what_is_compared(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """No admission leaves a row so. Its transaction keeps the endpoint it has, and
    an owner that keeps the heartbeat's holds another."""
    db, private, boot = _store(leased=True)
    db.gateway_authorizations[AUTH_ID]["selected_endpoint_id"] = "anthropic/other"
    _use(monkeypatch, _client(_Door({"Status": "accepted", "Deadline": DEADLINE, "Hold": {
        "Before": 0, "Counts": _COUNTS_10, "Endpoint": "anthropic/test",
    }})))
    with caplog.at_level("INFO", logger="trusted_router"):
        assert _beat(private, boot, _raw(1), _rules_settings(rules=True, fields=True))["accepted"] is True
    assert db.gateway_authorizations[AUTH_ID]["selected_endpoint_id"] == "anthropic/other"
    assert _ends() == ["differs"]


def test_the_route_has_no_lines_while_the_rules_are_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _db, private, boot = _store(leased=True)
    _use(monkeypatch, _client(_Door(ACCEPT)))
    with caplog.at_level("INFO", logger="trusted_router"):
        assert _route(private, boot, _raw(1), _rules_settings(rules=False, fields=True))["accepted"] is True
    assert "fastpath.heartbeat_rules" not in caplog.text and shape_counts.HEARTBEAT_RULES.totals() == {}


# -- step 12: second mark, lease-owned heartbeats, refusal header -------------


SECOND_MARK_MODEL = "fixture-lab/model-v1"
SECOND_MARK_ENDPOINT = f"{SECOND_MARK_MODEL}@anthropic/prepaid"
SECOND_MARK_ALT_ENDPOINT = f"{SECOND_MARK_MODEL}@openai/prepaid"
SECOND_MARK_PRICES = canonical_pricing_snapshot(
    endpoint_pricing_document(
        [
            SimpleNamespace(
                id=SECOND_MARK_ENDPOINT,
                provider="anthropic",
                prompt_price_microdollars_per_million_tokens=1_000_000,
                completion_price_microdollars_per_million_tokens=2_000_000,
                request_price_microdollars=0,
            ),
            SimpleNamespace(
                id=SECOND_MARK_ALT_ENDPOINT,
                provider="openai",
                prompt_price_microdollars_per_million_tokens=1_000_000,
                completion_price_microdollars_per_million_tokens=2_000_000,
                request_price_microdollars=0,
            ),
        ]
    )
)


def _marked_settings(*, marked_heartbeats: bool = True) -> Settings:
    if not marked_heartbeats:
        return Settings(environment="test")
    return Settings(
        environment="test",
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_heartbeat_fields=True,
        fastpath_heartbeat_rules=True,
        fastpath_marked_heartbeats=True,
    )


def _store_second_marked(
    *,
    settled: bool = False,
    estimated_microdollars: int = 300,
    lease_mark: str | None = "settle,hb",
    authorization_id: str = AUTH_ID,
) -> tuple[FakeSpannerDatabase, Any, Any]:
    """Seed a valid second-marked row directly (lease_mark='settle,hb',
    heartbeat_seq=0, other heartbeat columns NULL) without changing admission."""
    private, boot = _boot("boot-step12", "sha256:" + "cc" * 32)
    store, db = make_fake_store(request_record_write_mode="typed")
    db.now = NOW
    configure_store(store)
    created_iso = NOW.isoformat().replace("+00:00", "Z")
    authorization = GatewayAuthorization(
        id=authorization_id,
        workspace_id="ws-made-up",
        key_hash="kh-made-up",
        model_id=SECOND_MARK_MODEL,
        provider="anthropic",
        endpoint_id=SECOND_MARK_ENDPOINT,
        candidate_model_ids=[SECOND_MARK_MODEL, SECOND_MARK_MODEL],
        candidate_endpoint_ids=[SECOND_MARK_ENDPOINT, SECOND_MARK_ALT_ENDPOINT],
        usage_type=UsageType.CREDITS,
        estimated_microdollars=estimated_microdollars,
        credit_reservation_id="reservation-made-up",
        settled=False,
        settlement="local",
        pricing_snapshot=SECOND_MARK_PRICES,
        heartbeat_seq=0,
        stage_d_reason="ok",
        stage_d_prompt_tokens=100,
        stage_d_max_output_tokens=100,
        stage_d_boot_kid=boot.kid,
        fastpath_envelope=ENVELOPE,
        fastpath_end_of_life="2026-09-02T02:20:30Z",
        lease_mark=lease_mark,
        created_at=created_iso,
    )

    def seed(transaction: Any) -> None:
        insert_reservation(
            transaction,
            _ParamTypes,
            reservation_id="reservation-made-up",
            workspace_id="ws-made-up",
            key_hash="kh-made-up",
            ws_shard=0,
            credit_shard=0,
            key_shard=0,
            credit_reserved_micro=0,
            key_reserved_micro=0,
            hold_usage_type="Credits",
            authorization_id=authorization_id,
            idempotency_scope=None,
            idempotency_fingerprint=None,
            expires_at=NOW + timedelta(seconds=8700),
        )
        insert_gateway_authorization(
            transaction, _ParamTypes, authorization, created_at=NOW, lease_id="lease-made-up",
        )

    db.run_in_transaction(seed)
    if settled:
        authorization.record_finalization(
            success=False,
            actual_microdollars=0,
            selected_usage_type=UsageType.CREDITS,
            generation=None,
        )
        db.run_in_transaction(
            lambda txn: mark_gateway_authorization_settled(txn, _ParamTypes, authorization)
        )
        db.reservations["reservation-made-up"]["settled"] = True
    store.observe_gateway_boot(boot)
    return db, private, boot


def _raw_marked(
    seq: int = 1,
    *,
    endpoint_id: str = SECOND_MARK_ENDPOINT,
    output_tokens: int = 10,
    input_tokens: int = 100,
    stream: bool = True,
    started_at_ms: int | None = None,
    authorization_id: str = AUTH_ID,
) -> bytes:
    body = json.loads(_literal("heartbeat_request.json"))
    body["authorization_id"] = authorization_id
    body["seq"] = seq
    body["selected_endpoint_id"] = endpoint_id
    body["stream"] = stream
    body["usage"]["input_tokens"] = input_tokens
    body["usage"]["output_tokens"] = output_tokens
    if started_at_ms is not None:
        body["started_at_ms"] = started_at_ms
    return json.dumps(body, separators=(",", ":")).encode()


def _track_writes(
    monkeypatch: pytest.MonkeyPatch, db: FakeSpannerDatabase,
) -> dict[str, int]:
    """Count calls to SpannerStore.heartbeat_gateway_typed and db.run_in_transaction."""
    counts = {"typed": 0, "txns": 0, "updates_before": db.transaction_execute_update_calls}
    real_typed = SpannerStore.heartbeat_gateway_typed
    real_txn = db.run_in_transaction

    def counted_typed(self: SpannerStore, *args: Any, **kwargs: Any) -> Any:
        counts["typed"] += 1
        return real_typed(self, *args, **kwargs)

    def counted_txn(fn: Any, *args: Any, **kwargs: Any) -> Any:
        counts["txns"] += 1
        return real_txn(fn, *args, **kwargs)

    monkeypatch.setattr(SpannerStore, "heartbeat_gateway_typed", counted_typed)
    monkeypatch.setattr(db, "run_in_transaction", counted_txn)
    return counts


def _assert_zero_heartbeat_writes(
    db: FakeSpannerDatabase, counts: dict[str, int], initial_expiry: datetime,
) -> None:
    assert counts["typed"] == 0
    assert counts["txns"] == 0
    assert db.transaction_execute_update_calls == counts["updates_before"]
    row = db.gateway_authorizations[AUTH_ID]
    assert row["heartbeat_seq"] == 0
    assert row["heartbeat_at"] is None
    assert row["heartbeat_hash"] is None
    assert row["delivered_usage"] is None
    assert row["started_at"] is None
    assert row["selected_endpoint_id"] is None
    assert db.reservations["reservation-made-up"]["expires_at"] == initial_expiry


def test_forward_replay_and_owner_enforced_divergence_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    authorization = _authorization(leased=True, boot_kid="boot-a")
    kwargs: dict[str, Any] = {
        "seq": 2,
        "digest": b"\x00" * 32,
        "counts": _COUNTS_10,
        "running": 120,
        "selected_endpoint_id": "anthropic/test",
        "send_fields": True,
        "tell": True,
    }

    # replay is True when Hold.Before == seq, False when Hold.Before < seq or Hold is absent.
    fresh = fh.forward(
        _client(_Door({
            "Status": "accepted",
            "Deadline": DEADLINE,
            "Hold": {"Before": 1, "Counts": _COUNTS_10, "Endpoint": "anthropic/test"},
        })),
        authorization,
        **kwargs,
    )
    assert fresh.accepted and fresh.replay is False

    replayed = fh.forward(
        _client(_Door({
            "Status": "accepted",
            "Deadline": DEADLINE,
            "Hold": {"Before": 2, "Counts": _COUNTS_10, "Endpoint": "anthropic/test"},
        })),
        authorization,
        **kwargs,
    )
    assert replayed.accepted and replayed.replay is True

    without_hold = fh.forward(_client(_Door(ACCEPT)), authorization, **kwargs)
    assert without_hold.accepted and without_hold.replay is False

    # With owner_enforced=True, owner hold-rule rejections are expected refusals, not divergences.
    for rule in ("endpoint_mismatch", "usage_regression"):
        caplog.clear()
        with caplog.at_level("WARNING", logger="trusted_router.fastpath"):
            refused = fh.forward(
                _client(_Door({"Status": "rejected", "Hold": {"Before": 1, "Rule": rule}})),
                authorization,
                owner_enforced=True,
                **kwargs,
            )
        assert refused.reason == rule and refused.replay is False
        assert "fastpath.heartbeat_divergence" not in caplog.text

    # With owner_enforced=True, INVALID and rule-less REJECTED still log heartbeat_divergence.
    for answer in (
        {"Status": "invalid"},
        {"Status": "rejected"},
        {"Status": "rejected", "Hold": {"Before": 1}},
    ):
        caplog.clear()
        with caplog.at_level("WARNING", logger="trusted_router.fastpath"):
            diverged = fh.forward(
                _client(_Door(answer)),
                authorization,
                owner_enforced=True,
                **kwargs,
            )
        assert diverged.reason == "out_of_cohort"
        assert "fastpath.heartbeat_divergence" in caplog.text

    # With owner_enforced=False (default), REJECTED with a hold rule still logs heartbeat_divergence.
    caplog.clear()
    with caplog.at_level("WARNING", logger="trusted_router.fastpath"):
        unexpected = fh.forward(
            _client(_Door({"Status": "rejected", "Hold": {"Before": 1, "Rule": "endpoint_mismatch"}})),
            authorization,
            **kwargs,
        )
    assert unexpected.reason == "endpoint_mismatch"
    assert "fastpath.heartbeat_divergence" in caplog.text


@pytest.mark.parametrize("marked_heartbeats", [True, False], ids=["switches_on", "switches_off"])
def test_second_marked_stream_accepts_seq1_replay_seq2_and_prompt_overrun_with_zero_writes(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    marked_heartbeats: bool,
) -> None:
    """A second-marked row skips heartbeat_gateway_typed and writes nothing to
    Spanner, regardless of switches. Seq 1, seq 2, replays, and prompt overrun
    clamping all reach the owner with fields, tell, and Row."""
    db, private, boot = _store_second_marked()
    initial_expiry = db.reservations["reservation-made-up"]["expires_at"]
    counts = _track_writes(monkeypatch, db)
    counts_20 = {**_COUNTS_10, "output_tokens": 20}
    counts_overrun = {**_COUNTS_10, "input_tokens": 400, "output_tokens": 20}
    door = _Door(
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": _COUNTS_10, "Endpoint": SECOND_MARK_ENDPOINT}},
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 1, "Counts": _COUNTS_10, "Endpoint": SECOND_MARK_ENDPOINT}},
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 1, "Counts": counts_20, "Endpoint": SECOND_MARK_ENDPOINT}},
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 2, "Counts": counts_20, "Endpoint": SECOND_MARK_ENDPOINT}},
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 2, "Counts": counts_overrun, "Endpoint": SECOND_MARK_ENDPOINT}},
    )
    _use(monkeypatch, _client(door))
    settings = _marked_settings(marked_heartbeats=marked_heartbeats)
    _forget()

    with caplog.at_level("INFO", logger="trusted_router"):
        r1 = _route(private, boot, _raw_marked(1, output_tokens=10), settings)
        r1_replay = _route(private, boot, _raw_marked(1, output_tokens=10), settings)
        r2 = _route(private, boot, _raw_marked(2, output_tokens=20), settings)
        r2_replay = _route(private, boot, _raw_marked(2, output_tokens=20), settings)
        r3_overrun = _route(private, boot, _raw_marked(3, input_tokens=400, output_tokens=20), settings)

    assert r1 == {"accepted": True, "seq": 1, "expires_at_ms": DEADLINE_MS, "cap_micro": 300, "running_micro": 120}
    assert r1_replay == r1
    assert r2 == {"accepted": True, "seq": 2, "expires_at_ms": DEADLINE_MS, "cap_micro": 300, "running_micro": 140}
    assert r2_replay == r2
    assert r3_overrun == {"accepted": True, "seq": 3, "expires_at_ms": DEADLINE_MS, "cap_micro": 300, "running_micro": 440}

    _assert_zero_heartbeat_writes(db, counts, initial_expiry)

    bodies = door.bodies()
    assert len(bodies) == 5
    # Every call sends Counts, Endpoint, Tell, and Row even when switches are off.
    for body in bodies:
        assert body["Tell"] is True
        assert body["Endpoint"] == SECOND_MARK_ENDPOINT
        assert isinstance(body["Counts"], dict)
        assert body["Row"]["Lease"] == "lease-made-up"
    assert "Basis" in bodies[0] and "EchoGranted" not in bodies[0]
    assert "Basis" in bodies[1] and "EchoGranted" not in bodies[1]
    assert "Basis" not in bodies[2] and bodies[2]["EchoGranted"] is True
    assert bodies[4]["Running"] == 300  # clamped to cap_micro for the owner

    assert shape_counts.HEARTBEATS.pending() == {"leased.accepted": 3, "leased.replay": 2}
    if marked_heartbeats:
        assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 5, "heartbeat_marked": 5}
    else:
        assert shape_counts.HEARTBEAT_RULES.totals() == {}
    assert _apart(caplog) == []
    assert "heartbeat_rules_differ" not in caplog.text
    assert "heartbeat_divergence" not in caplog.text


@pytest.mark.parametrize("marked_heartbeats", [True, False], ids=["header_on", "header_off"])
@pytest.mark.parametrize(
    ("owner_answer", "endpoint_id", "expected_reason", "expect_divergence", "expected_end"),
    [
        (
            {"Status": "stale", "Hold": {"Before": 2, "Rule": "stale_seq"}},
            SECOND_MARK_ENDPOINT,
            "stale_seq",
            False,
            "heartbeat_marked",
        ),
        (
            {"Status": "rejected", "Hold": {"Before": 1, "Rule": "endpoint_mismatch"}},
            SECOND_MARK_ALT_ENDPOINT,
            "endpoint_mismatch",
            False,
            "heartbeat_marked",
        ),
        (
            {"Status": "rejected", "Hold": {"Before": 1, "Rule": "usage_regression"}},
            SECOND_MARK_ENDPOINT,
            "usage_regression",
            False,
            "heartbeat_marked",
        ),
        ({"Status": "decided"}, SECOND_MARK_ENDPOINT, "already_terminal", False, "decided"),
        ({"Status": "deadline_passed"}, SECOND_MARK_ENDPOINT, "already_terminal", False, "no_verdict"),
        ({"Status": "invalid"}, SECOND_MARK_ENDPOINT, "out_of_cohort", True, "differs"),
        ({"Status": "rejected"}, SECOND_MARK_ENDPOINT, "out_of_cohort", True, "differs"),
        ({"Status": "rejected", "Hold": {"Before": 1}}, SECOND_MARK_ENDPOINT, "out_of_cohort", True, "differs"),
        ({"Status": "stale"}, SECOND_MARK_ENDPOINT, "stale_seq", False, "differs"),
    ],
    ids=[
        "stale_seq",
        "endpoint_mismatch",
        "usage_regression",
        "decided",
        "deadline_passed",
        "invalid",
        "rejected_no_hold",
        "rejected_no_rule",
        "stale_no_hold",
    ],
)
def test_second_marked_owner_refusals_and_refusal_header(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    marked_heartbeats: bool,
    owner_answer: dict[str, Any],
    endpoint_id: str,
    expected_reason: str,
    expect_divergence: bool,
    expected_end: str,
) -> None:
    db, private, boot = _store_second_marked()
    initial_expiry = db.reservations["reservation-made-up"]["expires_at"]
    counts = _track_writes(monkeypatch, db)
    door = _Door(owner_answer)
    _use(monkeypatch, _client(door))
    settings = _marked_settings(marked_heartbeats=marked_heartbeats)
    _forget()

    with caplog.at_level("INFO", logger="trusted_router.fastpath"), pytest.raises(HTTPException) as raised:
        _route(private, boot, _raw_marked(2, endpoint_id=endpoint_id), settings)

    assert raised.value.status_code == 409
    assert raised.value.detail == _json(f"rejection_{expected_reason}.json")
    expected_headers = {gateway.HEARTBEAT_REFUSAL_BY_HEADER: "owner"} if marked_heartbeats else None
    assert raised.value.headers == expected_headers
    assert len(door.seen) == 1
    _assert_zero_heartbeat_writes(db, counts, initial_expiry)
    assert ("fastpath.heartbeat_divergence" in caplog.text) is expect_divergence
    assert shape_counts.HEARTBEATS.pending() == {f"refused.owner.{expected_reason}": 1}
    if marked_heartbeats:
        assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, expected_end: 1}
        if expected_end in fh.APART:
            assert _apart(caplog) == [
                f"fastpath.heartbeat_rules_apart process={shape_counts.PROCESS} "
                f"end={expected_end} number=1 authorization_id={AUTH_ID} seq=2"
            ]
        else:
            assert _apart(caplog) == []
        assert ("fastpath.heartbeat_rules_differ" in caplog.text) is (expected_end == "differs")
    else:
        assert shape_counts.HEARTBEAT_RULES.totals() == {}
        assert _apart(caplog) == []
        assert "fastpath.heartbeat_rules_differ" not in caplog.text


def test_second_marked_accepted_without_hold_counts_as_differs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An accepted answer missing Hold despite Tell=True on a second-marked
    stream counts as differs with a heartbeat_rules_differ line, not
    heartbeat_marked."""
    _db, private, boot = _store_second_marked()
    _use(monkeypatch, _client(_Door({"Status": "accepted", "Deadline": DEADLINE})))
    settings = _marked_settings(marked_heartbeats=True)
    _forget()

    with caplog.at_level("INFO", logger="trusted_router.fastpath"):
        got = _route(private, boot, _raw_marked(1), settings)

    assert got["accepted"] is True
    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, "differs": 1}
    assert _apart(caplog) == []
    assert "fastpath.heartbeat_rules_differ" in caplog.text


@pytest.mark.parametrize(
    ("seq", "owner_answer", "expected_owner_before"),
    [
        (1, {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 2}}, "2"),
        (1, {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0}}, "0"),
        (
            1,
            {
                "Status": "accepted",
                "Deadline": DEADLINE,
                "Hold": {"Before": 2, "Counts": _COUNTS_10, "Endpoint": SECOND_MARK_ENDPOINT},
            },
            "2",
        ),
        (
            2,
            {
                "Status": "accepted",
                "Deadline": DEADLINE,
                "Hold": {"Before": 0, "Counts": _COUNTS_10, "Endpoint": SECOND_MARK_ENDPOINT},
            },
            "0",
        ),
        (
            2,
            {
                "Status": "accepted",
                "Deadline": DEADLINE,
                "Hold": {"Before": 3, "Counts": _COUNTS_10, "Endpoint": SECOND_MARK_ENDPOINT},
            },
            "3",
        ),
        (
            1,
            {
                "Status": "accepted",
                "Deadline": DEADLINE,
                "Hold": {
                    "Before": 0,
                    "Counts": {**_COUNTS_10, "output_tokens": 99},
                    "Endpoint": SECOND_MARK_ENDPOINT,
                },
            },
            "0",
        ),
        (
            1,
            {
                "Status": "accepted",
                "Deadline": DEADLINE,
                "Hold": {"Before": 0, "Counts": _COUNTS_10, "Endpoint": SECOND_MARK_ALT_ENDPOINT},
            },
            "0",
        ),
    ],
    ids=[
        "seq1_before2_no_snapshot",
        "seq1_before0_no_snapshot",
        "seq1_before2_with_snapshot",
        "seq2_before0_impossible",
        "seq2_before3_impossible",
        "seq1_wrong_counts",
        "seq1_wrong_endpoint",
    ],
)
def test_second_marked_impossible_accepted_answers_count_as_differs_without_changing_response(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    seq: int,
    owner_answer: dict[str, Any],
    expected_owner_before: str,
) -> None:
    """An accepted answer on a second-marked stream with missing snapshot
    fields, mismatched counts or endpoint, or an impossible prior sequence
    counts as differs and logs heartbeat_rules_differ while keeping the client
    response identical."""
    _db, private, boot = _store_second_marked()
    _use(monkeypatch, _client(_Door(owner_answer)))
    settings = _marked_settings(marked_heartbeats=True)
    _forget()

    with caplog.at_level("INFO", logger="trusted_router.fastpath"):
        got = _route(private, boot, _raw_marked(seq, output_tokens=10), settings)

    assert got == {
        "accepted": True,
        "seq": seq,
        "expires_at_ms": DEADLINE_MS,
        "cap_micro": 300,
        "running_micro": 120,
    }
    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, "differs": 1}
    assert _apart(caplog) == []
    assert f"fastpath.heartbeat_rules_differ authorization_id={AUTH_ID} seq={seq} " in caplog.text
    assert f"owner_before={expected_owner_before} " in caplog.text


@pytest.mark.parametrize(
    ("seq", "owner_answer", "expected_reason", "expected_end"),
    [
        (2, {"Status": "stale", "Hold": {"Before": 1, "Rule": "stale_seq"}}, "stale_seq", "differs"),
        (1, {"Status": "stale", "Hold": {"Before": 0, "Rule": "stale_seq"}}, "stale_seq", "differs"),
        (1, {"Status": "rejected", "Hold": {"Before": 0, "Rule": "endpoint_mismatch"}}, "endpoint_mismatch", "differs"),
        (2, {"Status": "rejected", "Hold": {"Before": 2, "Rule": "endpoint_mismatch"}}, "endpoint_mismatch", "differs"),
        (2, {"Status": "rejected", "Hold": {"Before": 0, "Rule": "usage_regression"}}, "usage_regression", "differs"),
        (2, {"Status": "rejected", "Hold": {"Before": 2, "Rule": "usage_regression"}}, "usage_regression", "differs"),
        (
            2,
            {
                "Status": "stale",
                "Hold": {
                    "Before": 2,
                    "Rule": "stale_seq",
                    "Counts": _COUNTS_10,
                    "Endpoint": SECOND_MARK_ENDPOINT,
                },
            },
            "stale_seq",
            "differs",
        ),
        (2, {"Status": "rejected", "Hold": {"Before": 0, "Rule": "endpoint_mismatch"}}, "endpoint_mismatch", "heartbeat_marked"),
        (1, {"Status": "stale", "Hold": {"Before": 1, "Rule": "stale_seq"}}, "stale_seq", "heartbeat_marked"),
    ],
    ids=[
        "stale_seq_before_lt_seq",
        "stale_seq_before_zero",
        "endpoint_mismatch_on_seq1",
        "endpoint_mismatch_before_ge_seq",
        "usage_regression_before_zero",
        "usage_regression_before_ge_seq",
        "refusal_carrying_snapshot",
        "valid_seq2_no_prior_endpoint_mismatch",
        "valid_seq1_hash_conflict_stale_seq",
    ],
)
def test_second_marked_refusal_sequence_and_snapshot_bounds(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    seq: int,
    owner_answer: dict[str, Any],
    expected_reason: str,
    expected_end: str,
) -> None:
    """Owner refusals on a second-marked stream earn heartbeat_marked only when
    the prior sequence is possible for the rule and no snapshot fields are
    carried; impossible refusals count as differs without changing the 409
    response."""
    _db, private, boot = _store_second_marked()
    _use(monkeypatch, _client(_Door(owner_answer)))
    settings = _marked_settings(marked_heartbeats=True)
    _forget()

    with caplog.at_level("INFO", logger="trusted_router.fastpath"), pytest.raises(HTTPException) as raised:
        _route(private, boot, _raw_marked(seq, output_tokens=10), settings)

    assert raised.value.status_code == 409
    assert raised.value.detail == _json(f"rejection_{expected_reason}.json")
    assert raised.value.headers == {gateway.HEARTBEAT_REFUSAL_BY_HEADER: "owner"}
    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, expected_end: 1}
    assert _apart(caplog) == []
    assert ("fastpath.heartbeat_rules_differ" in caplog.text) is (expected_end == "differs")


@pytest.mark.parametrize("marked_heartbeats", [True, False], ids=["header_on", "header_off"])
@pytest.mark.parametrize(
    "case",
    [
        "token_overrun",
        "charge_over_ceiling",
        "pricing_endpoint_mismatch",
        "settled_row",
        "non_stream",
        "double_fault_pure_before_owner",
        "boot_not_accepted",
        "unknown_authorization",
        "non_typed_store",
        "bad_started_at",
        "bad_usage",
    ],
)
def test_second_marked_python_refusals_run_before_owner_and_set_refusal_header(
    monkeypatch: pytest.MonkeyPatch,
    marked_heartbeats: bool,
    case: str,
) -> None:
    settled = case == "settled_row"
    est = 10 if case == "charge_over_ceiling" else 300
    db, private, boot = _store_second_marked(settled=settled, estimated_microdollars=est)
    initial_expiry = db.reservations["reservation-made-up"]["expires_at"]
    counts = _track_writes(monkeypatch, db)
    door = _Door(ACCEPT)
    _use(monkeypatch, _client(door))
    settings = _marked_settings(marked_heartbeats=marked_heartbeats)
    _forget()

    signer = private
    raw = _raw_marked(1)
    expected_status = 409
    expected_reason: str | None = None

    if case == "token_overrun":
        raw = _raw_marked(1, output_tokens=101)
        expected_reason = "usage_exceeds_cap"
    elif case == "charge_over_ceiling":
        raw = _raw_marked(1, output_tokens=10)
        expected_reason = "usage_exceeds_cap"
    elif case == "pricing_endpoint_mismatch":
        raw = _raw_marked(1, endpoint_id="anthropic/unpriced")
        expected_reason = "endpoint_mismatch"
    elif case == "settled_row":
        expected_reason = "already_terminal"
    elif case == "non_stream":
        raw = _raw_marked(1, stream=False)
        expected_reason = "out_of_cohort"
    elif case == "double_fault_pure_before_owner":
        # Both an owner rule fault (seq=2 on alt endpoint) and a Python pure fault
        # (token overrun): Python refuses before the owner is ever called.
        raw = _raw_marked(2, endpoint_id=SECOND_MARK_ALT_ENDPOINT, output_tokens=101)
        expected_reason = "usage_exceeds_cap"
    elif case == "boot_not_accepted":
        signer = _boot("boot-wrong", "sha256:" + "dd" * 32)[0]
        expected_status = 401
        expected_reason = "boot_not_accepted"
    elif case == "unknown_authorization":
        raw = _raw_marked(1, authorization_id="gwa-missing-made-up")
        expected_status = 404
        expected_reason = "unknown_authorization"
    elif case == "non_typed_store":
        monkeypatch.setattr(gateway.STORE.target, "request_record_write_mode", "legacy")
        expected_reason = "out_of_cohort"
    elif case == "bad_started_at":
        raw = _raw_marked(1, started_at_ms=10**17)
        expected_status = 400
    elif case == "bad_usage":
        raw = _raw_marked(1, output_tokens=1 << 63)
        expected_status = 400

    with pytest.raises(HTTPException) as raised:
        _route(signer, boot, raw, settings)

    assert raised.value.status_code == expected_status
    if expected_reason is not None:
        assert raised.value.detail == _json(f"rejection_{expected_reason}.json")
    expected_headers = {gateway.HEARTBEAT_REFUSAL_BY_HEADER: "python"} if marked_heartbeats else None
    assert raised.value.headers == expected_headers
    assert door.seen == []
    _assert_zero_heartbeat_writes(db, counts, initial_expiry)


def test_refusal_header_absent_on_503s_and_set_on_non_second_marked_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    on = _marked_settings(marked_heartbeats=True)

    # 1. Kill switch 503 keeps exact Retry-After header and no refusal header.
    _db, private, boot = _store_second_marked()
    _use(monkeypatch, _client(_Door(ACCEPT)))
    disabled = on.model_copy(update={"stage_d_heartbeat_enabled": False})
    with pytest.raises(HTTPException) as kill_503:
        _route(private, boot, _raw_marked(1), disabled)
    assert kill_503.value.status_code == 503
    assert kill_503.value.headers == {"Retry-After": "1"}

    # 2. Unreadable row 503 carries no refusal header.
    db, private, boot = _store_second_marked()
    db.gateway_authorizations[AUTH_ID]["lease_mark"] = "settle"
    with pytest.raises(HTTPException) as unreadable_503:
        _route(private, boot, _raw_marked(1), on)
    assert unreadable_503.value.status_code == 503
    assert gateway.HEARTBEAT_REFUSAL_BY_HEADER not in (unreadable_503.value.headers or {})

    # 3. Owner unavailable 503 on a second-marked row (retry and missing client) carries no refusal header.
    for client_choice in ("retry", "none"):
        db, private, boot = _store_second_marked()
        initial_expiry = db.reservations["reservation-made-up"]["expires_at"]
        counts = _track_writes(monkeypatch, db)
        _use(monkeypatch, None if client_choice == "none" else _client(_Door(RETRY)))
        with pytest.raises(HTTPException) as owner_503:
            _route(private, boot, _raw_marked(1), on)
        assert owner_503.value.status_code == 503
        assert owner_503.value.headers == {"Retry-After": "1"}
        _assert_zero_heartbeat_writes(db, counts, initial_expiry)

    # 4. Non-second-marked leased row: row refusal sets python, owner refusal sets owner, 503 omits header.
    _db, private, boot = _store(leased=True)
    _use(monkeypatch, _client(_Door(
        {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": {**_COUNTS_10, "output_tokens": 20}, "Endpoint": "anthropic/test"}},
        {"Status": "rejected", "Hold": {"Before": 1, "Rule": "usage_regression"}},
        {"Status": "stale", "Hold": {"Before": 1, "Rule": "stale_seq"}},
    )))
    assert _route(private, boot, _raw(1, output_tokens=20), on)["accepted"] is True
    with pytest.raises(HTTPException) as row_refused:
        _route(private, boot, _raw(2, output_tokens=10), on)
    assert row_refused.value.status_code == 409
    assert row_refused.value.headers == {gateway.HEARTBEAT_REFUSAL_BY_HEADER: "python"}

    with pytest.raises(HTTPException) as owner_refused:
        _route(private, boot, _raw(2, output_tokens=30), on)
    assert owner_refused.value.status_code == 409
    assert owner_refused.value.headers == {gateway.HEARTBEAT_REFUSAL_BY_HEADER: "owner"}

    # 5. Unleased row refusal sets python when fastpath_marked_heartbeats is on.
    _db, private, boot = _store(leased=False)
    with pytest.raises(HTTPException) as unleased_refused:
        _route(private, boot, _raw(1, output_tokens=101), on)
    assert unleased_refused.value.status_code == 409
    assert unleased_refused.value.headers == {gateway.HEARTBEAT_REFUSAL_BY_HEADER: "python"}


@pytest.mark.parametrize("marked_heartbeats", [True, False], ids=["header_on", "header_off"])
def test_second_marked_heartbeat_seq_wire_range(
    monkeypatch: pytest.MonkeyPatch,
    marked_heartbeats: bool,
) -> None:
    """seq past signed int64 (9223372036854775808) on a second-marked first
    heartbeat is refused terminally as endpoint_mismatch (409) before calling
    the owner and without touching the front door breaker; the largest valid
    wire value (9223372036854775807) is forwarded to the owner."""
    max_int64 = (1 << 63) - 1
    db, private, boot = _store_second_marked()
    initial_expiry = db.reservations["reservation-made-up"]["expires_at"]
    counts = _track_writes(monkeypatch, db)
    door = _Door({"Status": "rejected", "Hold": {"Before": 0, "Rule": "endpoint_mismatch"}})
    client = _client(door)
    _use(monkeypatch, client)
    settings = _marked_settings(marked_heartbeats=marked_heartbeats)
    _forget()

    with pytest.raises(HTTPException) as overflow:
        _route(private, boot, _raw_marked(max_int64 + 1), settings)
    assert overflow.value.status_code == 409
    assert overflow.value.detail == _json("rejection_endpoint_mismatch.json")
    expected_py_headers = {gateway.HEARTBEAT_REFUSAL_BY_HEADER: "python"} if marked_heartbeats else None
    assert overflow.value.headers == expected_py_headers
    assert door.seen == []
    assert client._breakers == {}
    _assert_zero_heartbeat_writes(db, counts, initial_expiry)
    assert shape_counts.HEARTBEATS.pending() == {"refused.python.endpoint_mismatch": 1}

    # Largest valid int64 value is forwarded to the owner.
    with pytest.raises(HTTPException) as max_valid:
        _route(private, boot, _raw_marked(max_int64), settings)
    assert max_valid.value.status_code == 409
    assert max_valid.value.detail == _json("rejection_endpoint_mismatch.json")
    expected_owner_headers = {gateway.HEARTBEAT_REFUSAL_BY_HEADER: "owner"} if marked_heartbeats else None
    assert max_valid.value.headers == expected_owner_headers
    assert len(door.seen) == 1 and door.bodies()[0]["GatewaySeq"] == max_int64
    assert all(b.failures == 0 for b in client._breakers.values())
    _assert_zero_heartbeat_writes(db, counts, initial_expiry)


def test_second_marked_pure_refusals_and_owner_503_do_not_count_as_heartbeat_marked(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only actual owner verdicts count as heartbeat_marked. Python pure-check
    refusals on a second-marked row end as not_asked, and owner-unavailable
    503s end as no_verdict, each with its numbered apart line and zero
    heartbeat_marked counts."""
    settings = _marked_settings(marked_heartbeats=True)

    # 1. Python pure-check refusals (token overrun, charge over ceiling, pricing
    # mismatch, settled row, non-stream, seq overflow) count as not_asked, never heartbeat_marked.
    pure_cases = [
        ("token_overrun", False, 300, _raw_marked(1, output_tokens=101)),
        ("charge_over_ceiling", False, 10, _raw_marked(1, output_tokens=10)),
        ("pricing_mismatch", False, 300, _raw_marked(1, endpoint_id="anthropic/unpriced")),
        ("settled_row", True, 300, _raw_marked(1)),
        ("non_stream", False, 300, _raw_marked(1, stream=False)),
        ("seq_overflow", False, 300, _raw_marked(1 << 63)),
    ]
    for label, settled, est, raw in pure_cases:
        _db, private, boot = _store_second_marked(settled=settled, estimated_microdollars=est)
        door = _Door(ACCEPT)
        _use(monkeypatch, _client(door))
        _forget()
        caplog.clear()
        with caplog.at_level("INFO", logger="trusted_router.fastpath"), pytest.raises(HTTPException) as exc:
            _route(private, boot, raw, settings)
        assert exc.value.status_code == 409, label
        assert door.seen == [], label
        assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, "not_asked": 1}, label
        assert _apart(caplog) == [
            f"fastpath.heartbeat_rules_apart process={shape_counts.PROCESS} "
            f"end=not_asked number=1 authorization_id={AUTH_ID} seq={1 << 63 if label == 'seq_overflow' else 1}"
        ], label

    # 2. Owner-unavailable 503s (retry and missing front door client) end as
    # no_verdict with an apart line, never heartbeat_marked.
    for client_choice in ("retry", "none"):
        _db, private, boot = _store_second_marked()
        _use(monkeypatch, None if client_choice == "none" else _client(_Door(RETRY)))
        _forget()
        caplog.clear()
        with caplog.at_level("INFO", logger="trusted_router.fastpath"), pytest.raises(HTTPException) as exc:
            _route(private, boot, _raw_marked(1), settings)
        assert exc.value.status_code == 503, client_choice
        assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, "no_verdict": 1}, client_choice
        assert _apart(caplog) == [
            f"fastpath.heartbeat_rules_apart process={shape_counts.PROCESS} "
            f"end=no_verdict number=1 authorization_id={AUTH_ID} seq=1"
        ], client_choice


def test_step_12_held_back_stream_counts_in_held_back_and_others_do_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leased stream with lease_mark='settle' in a second-marked workspace
    whose id is in step 12's hundredth is counted in HEARTBEAT_RULES.held_back()
    keyed by <word>@<UTC admission hour> beside totals(); a non-held-back
    stream, a second-marked stream, and one with an unreadable admission time
    are not."""
    from trusted_router.services import fastpath_shares

    held_id = next(
        f"gwa-held12-{n:08d}"
        for n in range(2000)
        if fastpath_shares.held_back(f"gwa-held12-{n:08d}", fastpath_shares.STEP_HEARTBEATS)
    )
    regular_id = next(
        f"gwa-reg12-{n:08d}"
        for n in range(2000)
        if not fastpath_shares.held_back(f"gwa-reg12-{n:08d}", fastpath_shares.STEP_HEARTBEATS)
    )
    admitted_hour = NOW.strftime("%Y-%m-%dT%H")

    def seed_with_id(auth_id: str, lease_mark: str) -> tuple[FakeSpannerDatabase, Any, Any]:
        return _store_second_marked(authorization_id=auth_id, lease_mark=lease_mark)

    settings = Settings(
        environment="test",
        fastpath_pilot_enabled=True,
        fastpath_pilot_workspaces="ws-made-up",
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_settle_followups=True,
        fastpath_settle_mark_workspaces="ws-made-up",
        fastpath_heartbeat_fields=True,
        fastpath_heartbeat_rules=True,
        fastpath_marked_heartbeats=True,
        fastpath_heartbeat_mark_workspaces="ws-made-up",
    )

    # 1. Step-12 held-back stream (lease_mark="settle"): counted in both totals
    # and held_back under its UTC admission hour.
    _db, private, boot = seed_with_id(held_id, "settle")
    _use(
        monkeypatch,
        _client(
            _Door(
                {"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": _COUNTS_10, "Endpoint": SECOND_MARK_ENDPOINT}},
                {"Status": "rejected", "Hold": {"Before": 1, "Rule": "usage_regression"}},
            )
        ),
    )
    _forget()
    assert _route(private, boot, _raw_marked(1, authorization_id=held_id, output_tokens=10), settings)["accepted"] is True
    with pytest.raises(HTTPException) as regressed:
        _route(private, boot, _raw_marked(2, authorization_id=held_id, output_tokens=5), settings)
    assert regressed.value.status_code == 409
    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 2, "same": 2}
    assert shape_counts.HEARTBEAT_RULES.held_back() == {f"same@{admitted_hour}": 2}

    # 2. Non-held-back stream with lease_mark="settle": counted in totals alone.
    _db, private, boot = seed_with_id(regular_id, "settle")
    _use(
        monkeypatch,
        _client(_Door({"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": _COUNTS_10, "Endpoint": SECOND_MARK_ENDPOINT}})),
    )
    _forget()
    assert _route(private, boot, _raw_marked(1, authorization_id=regular_id, output_tokens=10), settings)["accepted"] is True
    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, "same": 1}
    assert shape_counts.HEARTBEAT_RULES.held_back() == {}

    # 3. Second-marked stream (lease_mark="settle,hb"): counted as heartbeat_marked, not held_back.
    _db, private, boot = seed_with_id(held_id, "settle,hb")
    _use(
        monkeypatch,
        _client(_Door({"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": _COUNTS_10, "Endpoint": SECOND_MARK_ENDPOINT}})),
    )
    _forget()
    assert _route(private, boot, _raw_marked(1, authorization_id=held_id, output_tokens=10), settings)["accepted"] is True
    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, "heartbeat_marked": 1}
    assert shape_counts.HEARTBEAT_RULES.held_back() == {}

    # 4. Held-back stream whose created_at cannot be read fails closed (not counted in held_back).
    _db, private, boot = seed_with_id(held_id, "settle")
    real_get = SpannerStore.get_gateway_authorization

    def get_without_created_at(self: SpannerStore, authorization_id: str) -> Any:
        row = real_get(self, authorization_id)
        if row is not None and row.id == held_id:
            row.created_at = ""
        return row

    monkeypatch.setattr(SpannerStore, "get_gateway_authorization", get_without_created_at)
    _use(
        monkeypatch,
        _client(_Door({"Status": "accepted", "Deadline": DEADLINE, "Hold": {"Before": 0, "Counts": _COUNTS_10, "Endpoint": SECOND_MARK_ENDPOINT}})),
    )
    _forget()
    assert _route(private, boot, _raw_marked(1, authorization_id=held_id, output_tokens=10), settings)["accepted"] is True
    assert shape_counts.HEARTBEAT_RULES.totals() == {"arrived": 1, "same": 1}
    assert shape_counts.HEARTBEAT_RULES.held_back() == {}
