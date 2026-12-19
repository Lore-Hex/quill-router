"""Generate golden answers for a marked settle (design doc section 4.2).

Run: PYTHONPATH=src .venv/bin/python -m scripts.generate_marked_settle_answers
Copy the output unchanged to
enclave-go/internal/trustedrouter/testdata/marked_settle_answers.json in the
gateway repository. Neither the generator nor its tests contact a service or
database, and neither reads the gateway tree.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import BackgroundTasks
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request

from trusted_router import billing_snapshot as billing
from trusted_router import config
from trusted_router.async_settle_ticket import TicketSigner
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.detached_jws import TrustedKey, b64encode
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import fastpath_frontdoor as frontdoor
from trusted_router.services import fastpath_settle
from trusted_router.services.async_settle import Runtime
from trusted_router.storage import _STORE_PROXY, InMemoryStore, configure_store
from trusted_router.storage_gcp_authorize import snapshot_generation
from trusted_router.storage_models import GatewayAuthorization, Generation, SettleOutboxRow
from trusted_router.types import UsageType

DESTINATION = Path(__file__).resolve().parents[1] / "tests/fixtures/marked_settle_answers.json"

# Literals taken from the gateway fixture
# enclave-go/internal/trustedrouter/testdata/async_settlement/authorize_v1.json
# and the settle that fixtureUsage() builds in async_settlement_test.go
# (1 input token, 1 output token). The gateway test fails if these drift.
AUTHORIZATION_ID = "auth-v1"
GENERATION_ID = "gen-c7a73498dd8a5d59a705f482070c9e56"
WORKSPACE_ID = "ws-v1"
KEY_ID = "key-v1"
INVOCATION_NONCE = "nonce-v1"
RESERVATION_ID = "res-v1"
BILLING_AUTHORITY = "local"
JOURNAL_REGION = "us-central1"
OTHER_JOURNAL_REGION = "us-east1"
EPOCH = 1
OTHER_EPOCH = 2
ISSUER = "router-fixture"
AUDIENCE = "router-settlement"
TICKET_KID = "async-v1-fixture"
IAT = 1791244800
EXP = 1791245100
VERIFY_AT = 1791244801
SEED_HEX = "01" * 32
WRONG_SEED_HEX = "02" * 32
ENDPOINT_ID = "openai/billing-v1@openai/prepaid"
MODEL_ID = "openai/billing-v1"
PROVIDER = "openai"
SNAPSHOT_HASH = "39526c7fde5f32d133358b9e61ef0fff17e006f6c7f87fc5ec6dd211206c50ee"
PAYLOAD_HASH = "9965b739ebab44a1ab6ec7a947ce66cbf764da5dc11d5dd2d49f77f1e9d02386"
OTHER_PAYLOAD_HASH = "0" * 64
CHARGE_MICRO = 2
REAPED_SNAPSHOT_COST_MICRO = 1
OTHER_WINNER_COST_MICRO = 5
STATUS_URL = "/v1/settlements/auth-v1.settle"
FIXED_CREATED_AT = "2026-10-06T00:00:00Z"
# Present in the gateway's asyncReason allowlist (async_settlement.go).
SYNC_REQUIRED_REASON = "admission_stale"

BILLING_SNAPSHOT: dict[str, Any] = {
    "v": 1,
    "kind": "credits_endpoint",
    "candidates": [
        {
            "endpoint_id": ENDPOINT_ID,
            "model_id": MODEL_ID,
            "provider": PROVIDER,
            "usage_type": "Credits",
            "price_history_version": 1,
            "rates": {
                "input_micro_per_million": 500000,
                "output_micro_per_million": 500000,
                "cached_input_micro_per_million": 0,
                "cache_creation_micro_per_million": 0,
            },
            "tiers": [],
            "request_fee_micro": 0,
            "rounding": "half_up_per_million",
            "prompt_convention": "includes_cache",
            "output_convention": "includes_reasoning",
        }
    ],
    "minimum_charge": "one_micro_if_positive",
    "charge_cap": None,
    "tier_basis": "total_prompt",
    "tier_boundary": "inclusive",
    "tier_fallback": "last_tier",
}

RenderExc = Callable[[StarletteHTTPException], tuple[int, dict[str, Any]]]


class _StubStore(InMemoryStore):
    def __init__(self, *, authorization: GatewayAuthorization | None = None, database: Any = None) -> None:
        super().__init__()
        self._authorization = authorization
        self._database = database

    def get_gateway_authorization(self, authorization_id: str) -> GatewayAuthorization | None:
        if self._authorization is not None and authorization_id == self._authorization.id:
            return self._authorization
        return None

    def finalize_gateway_authorization(self, *args: Any, **kwargs: Any) -> bool:
        return True


class _StubFrontDoor:
    names_every_row = False

    def __init__(self, terminal: frontdoor.Terminal) -> None:
        self._terminal = terminal

    def settle(self, **_kwargs: Any) -> frontdoor.Terminal:
        return self._terminal


@contextmanager
def _with_store(store: _StubStore) -> Iterator[None]:
    previous = _STORE_PROXY.target
    configure_store(store)
    try:
        yield
    finally:
        configure_store(previous)


@contextmanager
def _offline_settings_env() -> Iterator[None]:
    previous = _STORE_PROXY.target
    with ExitStack() as stack:
        stack.enter_context(
            patch.dict(os.environ, {"TR_STORAGE_BACKEND": "memory", "TR_ENVIRONMENT": "test"}, clear=False)
        )
        # Skip reading any local key file under the user's home directory.
        stack.enter_context(patch.object(config, "_running_under_pytest", return_value=True))
        try:
            yield
        finally:
            configure_store(previous)


def _from_response(resp: Response) -> tuple[int, dict[str, Any]]:
    return resp.status_code, json.loads(bytes(resp.body))


def _make_exception_renderer() -> RenderExc:
    from trusted_router.main import create_app

    app = create_app(
        config.Settings(environment="test", service_surface="internal"),
        configure_store_arg=False,
        init_observability=False,
    )
    exc_handler = cast(Any, app.exception_handlers[StarletteHTTPException])
    request = Request({"type": "http", "path": "/internal/gateway/settle", "headers": []})

    def render_exc(exc: StarletteHTTPException) -> tuple[int, dict[str, Any]]:
        return _from_response(asyncio.run(exc_handler(request, exc)))

    return render_exc


def _capture_http_error(fn: Callable[[], Any], render_exc: RenderExc) -> tuple[int, dict[str, Any]]:
    try:
        result = fn()
    except StarletteHTTPException as exc:
        return render_exc(exc)
    raise AssertionError(f"expected HTTPException, got {result!r}")


def _capture_gateway(fn: Callable[[], Any], render_exc: RenderExc) -> tuple[int, dict[str, Any]]:
    try:
        result = fn()
    except StarletteHTTPException as exc:
        return render_exc(exc)
    if isinstance(result, Response):
        return _from_response(result)
    return _from_response(JSONResponse(jsonable_encoder(result)))


def _make_signer(seed_hex: str) -> TicketSigner:
    private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed_hex))
    trusted = TrustedKey(
        kid=TICKET_KID,
        purpose="async-settle-ticket",
        public_key_b64url=b64encode(private.public_key().public_bytes_raw()),
        iss=ISSUER,
        aud=AUDIENCE,
    )
    return TicketSigner(private, trusted)


def _base_authorization(*, snapshot: bool = False) -> GatewayAuthorization:
    return GatewayAuthorization(
        id=AUTHORIZATION_ID,
        workspace_id=WORKSPACE_ID,
        key_hash=KEY_ID,
        model_id=MODEL_ID,
        provider=PROVIDER,
        usage_type=UsageType.CREDITS,
        estimated_microdollars=10,
        credit_reservation_id=RESERVATION_ID,
        endpoint_id=ENDPOINT_ID,
        selected_endpoint_id=ENDPOINT_ID if snapshot else None,
        started_at=FIXED_CREATED_AT if snapshot else None,
        delivered_usage=(
            json.dumps(
                {
                    "input_tokens": 1,
                    "output_tokens": 0,
                    "cached_input_tokens": 0,
                    "cache_creation_tokens": 0,
                    "reasoning_tokens": 0,
                }
            )
            if snapshot
            else None
        ),
        created_at=FIXED_CREATED_AT,
        fastpath_envelope="sealed-fixture",
        stage_d_boot_kid="boot-fixture",
    )


def _settle_request() -> GatewaySettleRequest:
    return GatewaySettleRequest(
        authorization_id=AUTHORIZATION_ID,
        actual_input_tokens=1,
        actual_output_tokens=1,
        request_id="req-v1",
        finish_reason="stop",
        status="success",
        streamed=False,
        usage_estimated=False,
        elapsed_seconds=0.1,
        selected_model=MODEL_ID,
        selected_endpoint=ENDPOINT_ID,
        route_type="chat.completions",
        app="attested-gateway",
    )


def _outbox_row() -> SettleOutboxRow:
    return SettleOutboxRow(
        authorization_id=AUTHORIZATION_ID,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=CHARGE_MICRO,
        reservation_id=RESERVATION_ID,
        selected_endpoint_id=ENDPOINT_ID,
        model_id=MODEL_ID,
        selected_usage_type="Credits",
        settle_body="{}",
        created_at=FIXED_CREATED_AT,
        next_attempt_at=FIXED_CREATED_AT,
        async_version=1,
        workspace_id=WORKSPACE_ID,
        snapshot_hash=SNAPSHOT_HASH,
        payload_hash=PAYLOAD_HASH,
    )


def _async_request_bytes(signer: TicketSigner) -> bytes:
    claims: dict[str, Any] = {
        "authorization_id": AUTHORIZATION_ID,
        "generation_id": GENERATION_ID,
        "workspace_id": WORKSPACE_ID,
        "key_id": KEY_ID,
        "invocation_nonce": INVOCATION_NONCE,
        "billing_authority": BILLING_AUTHORITY,
        "journal_region": JOURNAL_REGION,
        "epoch": EPOCH,
        "snapshot_version": 1,
        "snapshot_hash": SNAPSHOT_HASH,
        "route_type": "chat.completions",
        "streamed": False,
        "reservation_id": RESERVATION_ID,
        "settle_origin": "typed",
        "async_eligible": True,
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": IAT,
        "exp": EXP,
    }
    ticket = signer.sign(claims, IAT)
    envelope = {
        "v": 1,
        "terminal_kind": "settle",
        "authorization_id": AUTHORIZATION_ID,
        "generation_id": GENERATION_ID,
        "workspace_id": WORKSPACE_ID,
        "key_id": KEY_ID,
        "invocation_nonce": INVOCATION_NONCE,
        "billing_authority": BILLING_AUTHORITY,
        "journal_region": JOURNAL_REGION,
        "epoch": EPOCH,
        "snapshot_version": 1,
        "snapshot_hash": SNAPSHOT_HASH,
        "route_type": "chat.completions",
        "streamed": False,
        "selected_endpoint": ENDPOINT_ID,
        "usage": {
            "uncached_input_tokens": 1,
            "total_prompt_tokens": 1,
            "output_tokens": 1,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 0,
        },
        "charge_micro": CHARGE_MICRO,
    }
    payload = {
        "billing_snapshot": BILLING_SNAPSHOT,
        "settlement_ticket": ticket,
        "raw_usage": {
            "input_tokens": 1,
            "output_tokens": 1,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 0,
        },
        "observed": {},
        "terminal": envelope,
    }
    return json.dumps(payload).encode("utf-8")


def _decided_authorization(
    terminal: frontdoor.Terminal,
    *,
    snapshot: bool = False,
    generation: Generation | None = None,
) -> GatewayAuthorization:
    auth = _base_authorization(snapshot=snapshot)
    decision = fastpath_settle.forward_terminal(
        cast(frontdoor.FrontDoorClient, _StubFrontDoor(terminal)),
        auth,
        success=True,
        charge=CHARGE_MICRO,
        generation=generation,
    )
    recorded_gen = decision.generation
    if decision.outcome == fastpath_settle.REAPED_SNAPSHOT and decision.success and recorded_gen is None:
        recorded_gen = snapshot_generation(auth, snapshot=decision.reap_snapshot)
    auth.record_finalization(
        success=decision.success,
        actual_microdollars=decision.charge,
        selected_usage_type=UsageType.CREDITS,
        generation=recorded_gen,
        outcome=decision.outcome,
    )
    return auth


def entries() -> list[dict[str, Any]]:
    with _offline_settings_env():
        render_exc = _make_exception_renderer()
        row = _outbox_row()
        req = _settle_request()
        signer = _make_signer(SEED_HEX)
        wrong_signer = _make_signer(WRONG_SEED_HEX)
        raw_async = _async_request_bytes(signer)
        parsed = handler.parse(raw_async)
        assert billing.canonical_hash(parsed.terminal) == PAYLOAD_HASH
        assert handler.price(parsed) == CHARGE_MICRO

        cases: list[dict[str, Any]] = []

        def add(
            table_row: str,
            mode: str,
            name: str,
            rendered: tuple[int, dict[str, Any]],
            *,
            never_given: bool = False,
        ) -> None:
            status, body = rendered
            entry: dict[str, Any] = {
                "row": table_row,
                "mode": mode,
                "name": name,
                "status": status,
                "body": body,
            }
            if never_given:
                entry["never_given"] = True
            cases.append(entry)

        # Row: finished: this body won (async-v1)
        # Made by services/async_settle_handler.response(row, duplicate=True),
        # resolving the settled authorization from STORE.get_gateway_authorization
        # via services/async_settle_handler.settlement.
        settled_auth = _base_authorization()
        settled_auth.record_finalization(
            success=True,
            actual_microdollars=CHARGE_MICRO,
            selected_usage_type=UsageType.CREDITS,
            generation=None,
        )
        with _with_store(_StubStore(authorization=settled_auth)):
            settled_dup = _from_response(handler.response(row, duplicate=True))
        assert settled_dup[1]["data"]["trusted_router_settlement"]["status_url"] == STATUS_URL
        add("finished_this_body_won", "async_v1", "settled_duplicate", settled_dup)

        # Row: finished: this body won (sync and older_wire)
        # Made by routes/internal/gateway._settle_gateway_authorization (the
        # fresh-winner plain settle dict, using money.money_pair for cost).
        open_auth = replace(_base_authorization(), fastpath_envelope=None)
        fixture_endpoint = ModelEndpoint(
            id=ENDPOINT_ID,
            model_id=MODEL_ID,
            provider=PROVIDER,
            usage_type=UsageType.CREDITS,
            upstream_id="billing-v1",
            prompt_price_microdollars_per_million_tokens=500_000,
            completion_price_microdollars_per_million_tokens=500_000,
            published_prompt_price_microdollars_per_million_tokens=500_000,
            published_completion_price_microdollars_per_million_tokens=500_000,
        )
        fixture_model = Model(
            id=MODEL_ID,
            name="billing-v1",
            provider=PROVIDER,
            context_length=4096,
            upstream_id="billing-v1",
        )
        settle_settings = config.Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=False,
        )
        with (
            _with_store(_StubStore(authorization=open_auth)),
            patch.object(gateway, "_select_authorized_endpoint", return_value=fixture_endpoint),
            patch.object(gateway, "_model_for_authorized_endpoint", return_value=fixture_model),
            patch.object(gateway, "_observe_provider_funding", return_value=None),
        ):
            fresh_settled = _capture_gateway(
                lambda: gateway._settle_gateway_authorization(
                    req,
                    success=True,
                    settings=settle_settings,
                    background_tasks=BackgroundTasks(),
                ),
                render_exc,
            )
        add("finished_this_body_won", "sync", "settled", fresh_settled)
        add("finished_this_body_won", "older_wire", "settled", fresh_settled)

        # Row: decided otherwise, or another body won (async-v1)
        # Made by services/async_settle_handler.duplicate_response raising
        # errors.api_error(409, ..., "conflict"), rendered by main.py's
        # StarletteHTTPException handler.
        conflict = _capture_http_error(
            lambda: handler.duplicate_response(replace(row, payload_hash=OTHER_PAYLOAD_HASH), row),
            render_exc,
        )
        add("decided_otherwise", "async_v1", "conflict", conflict)

        # Row: decided otherwise, or another body won (sync and older_wire)
        # Each decision comes from services/fastpath_settle.forward_terminal
        # applied with GatewayAuthorization.record_finalization (and
        # storage_gcp_authorize.snapshot_generation for reaped_snapshot), then
        # shaped by routes/internal/gateway._settled_replay_response ->
        # routes/internal/gateway._already_settled_gateway_data.
        other_generation = Generation.from_settle_body(
            authorization=_base_authorization(),
            provider_name=PROVIDER,
            model_id=MODEL_ID,
            usage_type=UsageType.CREDITS,
            provider=PROVIDER,
            body=req.model_dump(exclude_none=True),
            input_tokens=3,
            output_tokens=2,
            actual_cost_microdollars=OTHER_WINNER_COST_MICRO,
        )
        decided_variants: list[tuple[str, GatewayAuthorization]] = [
            (
                "refunded",
                _decided_authorization(
                    frontdoor.Terminal(
                        status=frontdoor.SETTLED,
                        kind="",
                        charge=0,
                        outcome="refunded",
                        cost=0,
                        cost_known=True,
                    )
                ),
            ),
            # fastpath_settle.forward_terminal folds REFUNDED_OUTCOMES
            # ("refunded" and "released") into success=False, so
            # record_finalization stores finalization_outcome="refunded".
            (
                "released",
                _decided_authorization(
                    frontdoor.Terminal(
                        status=frontdoor.SETTLED,
                        kind="",
                        charge=0,
                        outcome="released",
                        cost=0,
                        cost_known=True,
                    )
                ),
            ),
            (
                "reaped_snapshot",
                _decided_authorization(
                    frontdoor.Terminal(
                        status=frontdoor.SETTLED,
                        kind="",
                        charge=0,
                        outcome="reaped_snapshot",
                        cost=REAPED_SNAPSHOT_COST_MICRO,
                        cost_known=True,
                        # The lease names the heartbeat its reap charged at
                        # and sends that one's snapshot: the row's own
                        # heartbeat here, at the reap's cost.
                        snapshot_seq=1,
                        snapshot=frontdoor.ReapSnapshot(
                            counts={
                                "input_tokens": 1,
                                "output_tokens": 0,
                                "cache_read_input_tokens": 0,
                                "cache_creation_input_tokens": 0,
                                "price_tier_input_tokens": 0,
                                "reasoning_tokens": 0,
                            },
                            endpoint=ENDPOINT_ID,
                            charge=REAPED_SNAPSHOT_COST_MICRO,
                        ),
                    ),
                    snapshot=True,
                ),
            ),
            (
                "another_body_won",
                _decided_authorization(
                    frontdoor.Terminal(
                        status=frontdoor.WON,
                        kind="settle",
                        charge=OTHER_WINNER_COST_MICRO,
                        outcome="",
                        cost=0,
                        cost_known=False,
                    ),
                    generation=other_generation,
                ),
            ),
        ]
        rendered_decided: list[tuple[str, tuple[int, dict[str, Any]]]] = []
        for variant_name, auth in decided_variants:
            with _with_store(_StubStore(authorization=auth)):
                rendered_decided.append(
                    (
                        variant_name,
                        _capture_gateway(
                            lambda a=auth: gateway._settled_replay_response(
                                a,
                                body=req,
                                settings=settle_settings,
                            ),
                            render_exc,
                        ),
                    )
                )
        for mode in ("sync", "older_wire"):
            for variant_name, rendered in rendered_decided:
                add("decided_otherwise", mode, variant_name, rendered)

        # Row: no durable decision yet (async-v1)
        # Made by services/async_settle_handler.sync_required.
        sync_req = _from_response(handler.sync_required(SYNC_REQUIRED_REASON))
        add("no_durable_decision_yet", "async_v1", "sync_required", sync_req)

        # Row: no durable decision yet (sync and older_wire)
        # Made by services/async_settle_handler.unavailable (section 4.2 gives
        # sync mode's 503 on both sync and the older wire), rendered by main.py's
        # StarletteHTTPException handler.
        unavailable_503 = render_exc(handler.unavailable("lease_recorded"))
        add("no_durable_decision_yet", "sync", "unavailable", unavailable_503)
        add("no_durable_decision_yet", "older_wire", "unavailable", unavailable_503)

        # Row: ticket refused for authority epoch or journal region (async-v1)
        # Made by services/async_settle_handler._handle calling
        # async_settle_ticket.verify_ticket and translating ValueError to
        # errors.api_error(401, ..., "unauthorized"), rendered by main.py's
        # StarletteHTTPException handler.
        async_settings = config.Settings(
            environment="test",
            service_surface="internal",
            async_settle_enabled=True,
            async_settle_protection=True,
            async_settle_handoff_mode="memory",
        )
        runtime_bad_epoch = Runtime(
            signer=signer,
            admission=None,
            region=JOURNAL_REGION,
            epoch=OTHER_EPOCH,
            journal_region=JOURNAL_REGION,
            memory=None,
        )
        runtime_bad_region = Runtime(
            signer=signer,
            admission=None,
            region=OTHER_JOURNAL_REGION,
            epoch=EPOCH,
            journal_region=OTHER_JOURNAL_REGION,
            memory=None,
        )
        with (
            _with_store(_StubStore(database=object())),
            patch.object(handler, "time", SimpleNamespace(time=lambda: VERIFY_AT, monotonic=time.monotonic)),
        ):
            bad_epoch = _capture_http_error(
                lambda: handler._handle(
                    raw_async,
                    kind="settle",
                    runtime=runtime_bad_epoch,
                    settings=async_settings,
                    started=time.monotonic(),
                    synchronous=False,
                ),
                render_exc,
            )
            bad_region = _capture_http_error(
                lambda: handler._handle(
                    raw_async,
                    kind="settle",
                    runtime=runtime_bad_region,
                    settings=async_settings,
                    started=time.monotonic(),
                    synchronous=False,
                ),
                render_exc,
            )
        assert bad_epoch == bad_region
        add("ticket_refused_epoch_or_region", "async_v1", "unauthorized", bad_epoch)

        # Row: ticket refused for signature or binding (async-v1 and sync)
        # Made by services/async_settle_handler.verify raising
        # errors.api_error(401, ..., "unauthorized"), rendered by main.py's
        # StarletteHTTPException handler.
        runtime_wrong_key = Runtime(
            signer=wrong_signer,
            admission=None,
            region=JOURNAL_REGION,
            epoch=EPOCH,
            journal_region=JOURNAL_REGION,
            memory=None,
        )
        runtime_good = Runtime(
            signer=signer,
            admission=None,
            region=JOURNAL_REGION,
            epoch=EPOCH,
            journal_region=JOURNAL_REGION,
            memory=None,
        )
        bad_signature = _capture_http_error(
            lambda: handler.verify(parsed, runtime_wrong_key, "settle", VERIFY_AT),
            render_exc,
        )
        wrong_binding_input = replace(
            parsed,
            terminal=parsed.terminal.model_copy(update={"authorization_id": "auth-other"}),
        )
        bad_binding = _capture_http_error(
            lambda: handler.verify(wrong_binding_input, runtime_good, "settle", VERIFY_AT),
            render_exc,
        )
        assert bad_signature == bad_binding
        add("ticket_refused_signature_or_binding", "async_v1", "unauthorized", bad_signature)
        add("ticket_refused_signature_or_binding", "sync", "unauthorized", bad_signature)

        # Row: pending, a 202, never given (all three modes)
        # Made by services/async_settle_handler.response(row).
        pending_202 = _from_response(handler.response(row))
        add("pending_never_given", "async_v1", "accepted", pending_202, never_given=True)
        add("pending_never_given", "sync", "accepted", pending_202, never_given=True)
        add("pending_never_given", "older_wire", "accepted", pending_202, never_given=True)

        return cases


def render() -> str:
    return json.dumps(entries(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    DESTINATION.write_text(render())
