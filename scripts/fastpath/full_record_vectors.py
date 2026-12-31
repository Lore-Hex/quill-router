"""Golden version-1 full records sent by the router for leased settles.

Each case runs the real FrontDoorClient and router settle path (older wire,
sync mode, async-v1 finish, or outbox drain) with the store, outbox, catalog
and HTTP transport stood in for. tests/test_fastpath_full_record.py holds
fastpath/testdata/full_records_v1.json to this script.

    PYTHONPATH=src .venv/bin/python scripts/fastpath/full_record_vectors.py
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import hashlib
import json
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from trusted_router import async_settle_timing as timing  # noqa: E402
from trusted_router import billing_snapshot as billing  # noqa: E402
from trusted_router import (  # noqa: E402
    catalog,
    featherless_on_demand,
    stage_d,
    storage_gcp_io,
)
from trusted_router import config as tr_config  # noqa: E402
from trusted_router.async_settle_ticket import PURPOSE, TicketSigner  # noqa: E402
from trusted_router.catalog_data import Model, ModelEndpoint, Provider  # noqa: E402
from trusted_router.config import Settings  # noqa: E402
from trusted_router.detached_jws import TrustedKey, b64encode  # noqa: E402
from trusted_router.routes.internal import gateway  # noqa: E402
from trusted_router.schemas import GatewayAuthorizeRequest, GatewaySettleRequest  # noqa: E402
from trusted_router.services import (  # noqa: E402
    async_settle_handler,
    fastpath_frontdoor,
    settle_outbox_apply,
)
from trusted_router.services.async_settle import (  # noqa: E402
    Admission,
    AdmissionCache,
    DrainHealth,
    Runtime,
    snapshot_projection,
)
from trusted_router.stage_d import canonical_pricing_snapshot, endpoint_pricing_document, tariffs  # noqa: E402
from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED  # noqa: E402
from trusted_router.storage_models import (  # noqa: E402
    GatewayAuthorization,
    SettleOutboxRow,
    TypedFinalizeResult,
    generation_id_for_authorization,
)
from trusted_router.types import UsageType  # noqa: E402
from trusted_router.web_fetch import FETCH_MODEL_ID, FETCH_ROUTE_TYPE  # noqa: E402

OUTPUT = ROOT / "fastpath" / "testdata" / "full_records_v1.json"

PROVIDER_SLUG = "fixture-provider"
PROVIDER_NAME = "Fixture Provider"
MODEL_ID = "fixture-lab/model-v1"
ENDPOINT_CREDITS_ID = "fixture-lab/model-v1@fixture-provider/prepaid"
ENDPOINT_BYOK_ID = "fixture-lab/model-v1@fixture-provider/byok"
CREATED_AT = "2026-10-14T12:00:00Z"
NOW = int(dt.datetime(2026, 10, 14, 12, 0, 0, tzinfo=dt.UTC).timestamp())
TICKET_SEED = bytes.fromhex("11" * 32)
END_OF_LIFE = "2026-10-14T14:00:00Z"

PROVIDER = Provider(
    slug=PROVIDER_SLUG,
    name=PROVIDER_NAME,
    supports_chat=True,
    supports_prepaid=True,
    supports_byok=True,
)
MODEL = Model(
    id=MODEL_ID,
    name="Fixture Model V1",
    provider=PROVIDER_SLUG,
    context_length=128_000,
    prepaid_available=True,
    byok_available=True,
    prompt_price_microdollars_per_million_tokens=1_000_000,
    completion_price_microdollars_per_million_tokens=2_000_000,
    published_prompt_price_microdollars_per_million_tokens=1_000_000,
    published_completion_price_microdollars_per_million_tokens=2_000_000,
)
ENDPOINT_CREDITS = ModelEndpoint(
    id=ENDPOINT_CREDITS_ID,
    model_id=MODEL_ID,
    provider=PROVIDER_SLUG,
    usage_type="Credits",
    upstream_id="model-v1",
    supported_parameters=("max_tokens",),
    prompt_price_microdollars_per_million_tokens=1_000_000,
    completion_price_microdollars_per_million_tokens=2_000_000,
    published_prompt_price_microdollars_per_million_tokens=1_000_000,
    published_completion_price_microdollars_per_million_tokens=2_000_000,
)
ENDPOINT_BYOK = ModelEndpoint(
    id=ENDPOINT_BYOK_ID,
    model_id=MODEL_ID,
    provider=PROVIDER_SLUG,
    usage_type="BYOK",
    upstream_id="model-v1",
    supported_parameters=("max_tokens",),
    prompt_price_microdollars_per_million_tokens=1_000_000,
    completion_price_microdollars_per_million_tokens=2_000_000,
    published_prompt_price_microdollars_per_million_tokens=1_000_000,
    published_completion_price_microdollars_per_million_tokens=2_000_000,
)


def _priced_as_the_fixture(model_id: str, provider: str, **prices: Any) -> ModelEndpoint:
    """An endpoint by a name of the catalog's, at prices of the fixture's."""
    return dataclasses.replace(
        ENDPOINT_CREDITS, id=f"{model_id}@{provider}/prepaid", model_id=model_id, provider=provider, **prices)


FETCH = _priced_as_the_fixture(
    FETCH_MODEL_ID, "deepseek", prompt_price_microdollars_per_million_tokens=0,
    completion_price_microdollars_per_million_tokens=0, request_price_microdollars=792,
    published_prompt_price_microdollars_per_million_tokens=0,
    published_completion_price_microdollars_per_million_tokens=0)
ESTIMATED = _priced_as_the_fixture("abliterate/abliterate-0.3-fast", "abliterate")
SPEECH = _priced_as_the_fixture("google/gemini-3.8-flash-tts", "google-ai-studio")
TRANSCRIPTION = _priced_as_the_fixture("google/gemini-3.5-transcribe", "google-ai-studio")
QUOTE = featherless_on_demand._endpoint(
    "featherless/fixture-lab/model-v1", 1_000_000, 2_000_000, None, context=128_000, limit=None, tools=False)
FROZEN = (FETCH, ESTIMATED, SPEECH, TRANSCRIPTION, QUOTE)
# A model that the catalog still has, though not where a request was let in to
# it: at WITHDRAWN_ID.
FALLBACK = _priced_as_the_fixture("fixture-lab/model-v2", PROVIDER_SLUG)
WITHDRAWN_ID = f"{FALLBACK.model_id}@withdrawn-provider/prepaid"
# One that the catalog has left only for a customer's own provider key.
OWN_KEY_FALLBACK = dataclasses.replace(
    ENDPOINT_BYOK, id=f"fixture-lab/model-v3@{PROVIDER_SLUG}/byok", model_id="fixture-lab/model-v3")
FALLBACKS = (FALLBACK, OWN_KEY_FALLBACK)


# What the settle path asked of the store for each case's records: the
# authorization it found and the arguments of typed_finalize_leased_result.
# scripts/fastpath/leased_row_vectors.py makes the rows from them.
# The finalizes of the environment opened last, and each case's one.
_finalize_calls: list[tuple[str, GatewayAuthorization, dict[str, Any]]] = []
finalize_by_case: dict[str, tuple[str, GatewayAuthorization, dict[str, Any]]] = {}


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "environment": "test",
        "service_surface": "combined",
        "sentry_dsn": None,
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": "ws-vec-1",
        "fastpath_full_record": True,
        "settle_outbox_enabled": True,
        "async_settle_enabled": True,
        "async_settle_protection": True,
        "async_settle_fastpath_overlap_workspaces": "ws-vec-1",
    }
    values.update(overrides)
    # Settings reads its names in any case.
    clean_env = {name: value for name, value in os.environ.items() if not name.upper().startswith("TR_")}
    with (
        mock.patch.dict(os.environ, clean_env, clear=True),
        mock.patch.object(tr_config, "_running_under_pytest", lambda: True),
    ):
        return Settings(**values)


def _admission(idempotency_key: str) -> dict[str, Any]:
    """What every leased authorization is admitted with besides its money: the
    request's key, the caller's or one the authorize made, with the fingerprint
    of what was asked for; the boot whose enclave asked, without which the fast
    path passes a request over; and what its lease sealed."""
    request, _ = gateway._gateway_authorize_body(GatewayAuthorizeRequest(
        model=MODEL_ID, estimated_input_tokens=30, max_output_tokens=10, api_key_hash="key-vec-1",
    ))
    return {
        "idempotency_key": idempotency_key,
        "idempotency_fingerprint": gateway._gateway_authorize_fingerprint(
            workspace_id="ws-vec-1", key_hash="key-vec-1", body=request, idempotency_key=idempotency_key,
        ),
        "stage_d_boot_kid": "boot-vec-1",
        "fastpath_envelope": "ENVELOPE",
        "fastpath_end_of_life": END_OF_LIFE,
    }


def _authorization(authorization_id: str, **overrides: Any) -> GatewayAuthorization:
    values: dict[str, Any] = {
        "id": authorization_id,
        "workspace_id": "ws-vec-1",
        "key_hash": "key-vec-1",
        "model_id": MODEL_ID,
        "provider": PROVIDER_SLUG,
        "usage_type": UsageType.CREDITS,
        "estimated_microdollars": 1_000,
        "credit_reservation_id": f"res-{authorization_id}",
        "created_at": CREATED_AT,
        "requested_model_id": MODEL_ID,
        "candidate_model_ids": [MODEL_ID],
        "region": "us-central1",
        "endpoint_id": ENDPOINT_CREDITS_ID,
        "candidate_endpoint_ids": [ENDPOINT_CREDITS_ID],
        "invocation_nonce": f"nonce-{authorization_id}",
        **_admission(f"idem-{authorization_id}"),
    }
    values.update(overrides)
    return GatewayAuthorization(**values)


def _signer() -> TicketSigner:
    private = Ed25519PrivateKey.from_private_bytes(TICKET_SEED)
    public_raw = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )
    trusted = TrustedKey(
        "fixture-kid", PURPOSE, b64encode(public_raw), "router-fixture", "router-settlement",
    )
    return TicketSigner(private, trusted)


def _runtime() -> Runtime:
    cache = AdmissionCache(lambda _ws: Admission(0, 2), clock=lambda: 10.0)
    cache.health = DrainHealth(10.0, 0)
    return Runtime(_signer(), cache, "us-central1", 1)


class _InlineFrontDoorClient(fastpath_frontdoor.FrontDoorClient):
    """Calls the mock front door on the caller's thread, as the corpus's client
    does: no daemon thread, so no real wait that a busy machine could run out."""

    def _call(
        self,
        path: str,
        body: dict[str, Any],
        *,
        permits: threading.BoundedSemaphore | None = None,
        unserved_ok: bool = False,
        deadline: float | None = None,
        strict_json: bool = False,
        budget: fastpath_frontdoor.CallersBudget | None = None,
    ) -> dict[str, Any] | None:
        pool = permits if permits is not None else self._permits
        if not pool.acquire(blocking=False):
            return None
        try:
            if deadline is None:
                deadline = self._clock() + self._budget
            return self._call_within(path, body, deadline, unserved_ok, strict_json, budget)
        finally:
            pool.release()


def _make_client() -> tuple[fastpath_frontdoor.FrontDoorClient, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent.append({"path": request.url.path, "body": body})
        kind = "settle" if request.url.path == "/v1/settle" else "refund"
        charge = int(body["Charge"]) if kind == "settle" else 0
        return httpx.Response(
            200,
            json={"Status": "won", "Kind": kind, "Charge": charge},
        )

    client = _InlineFrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=5.0,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(handle),
    )
    return client, sent


class _FakeOutbox:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], SettleOutboxRow] = {}

    def enqueue(self, row: SettleOutboxRow, **_kwargs: Any) -> str:
        self.rows[(row.authorization_id, row.intent_kind)] = dataclasses.replace(row)
        return ENQ_INSERTED

    def get(self, authorization_id: str, intent_kind: str) -> SettleOutboxRow | None:
        row = self.rows.get((authorization_id, intent_kind))
        return dataclasses.replace(row) if row is not None else None


@contextmanager
def _patched_env(auth: GatewayAuthorization, cfg: Settings) -> Iterator[tuple[list[dict[str, Any]], _FakeOutbox]]:
    _finalize_calls.clear()
    state = {"auth": dataclasses.replace(auth)}
    outbox = _FakeOutbox()
    client, sent = _make_client()

    def finalize(authorization_id: str, **kwargs: Any) -> tuple[TypedFinalizeResult, GatewayAuthorization]:
        _finalize_calls.append((authorization_id, dataclasses.replace(state["auth"]), dict(kwargs)))
        finalized = dataclasses.replace(state["auth"])
        finalized.record_finalization(
            success=kwargs["success"],
            actual_microdollars=kwargs["actual_microdollars"],
            selected_usage_type=kwargs["selected_usage_type"],
            generation=kwargs.get("generation"),
            outcome=kwargs.get("outcome"),
        )
        state["auth"] = finalized
        return TypedFinalizeResult(True, True, True), finalized

    store = SimpleNamespace(
        _database=object(),
        get_gateway_authorization=lambda aid: (
            dataclasses.replace(state["auth"]) if aid == state["auth"].id else None
        ),
        typed_finalize_leased_result=finalize,
        record_gateway_outcome=lambda *_a, **_kw: None,
    )
    fake_time = SimpleNamespace(time=lambda: float(NOW), monotonic=lambda: 0.0)
    with (
        mock.patch.dict(catalog.PROVIDERS, {PROVIDER_SLUG: PROVIDER}),
        mock.patch.dict(catalog.MODELS, {
            MODEL_ID: MODEL, **{e.model_id: dataclasses.replace(MODEL, id=e.model_id, provider=e.provider) for e in (*FROZEN, *FALLBACKS)},
        }),
        mock.patch.dict(
            catalog.MODEL_ENDPOINTS,
            {e.id: e for e in (ENDPOINT_CREDITS, ENDPOINT_BYOK, *FROZEN, *FALLBACKS)},
        ),
        mock.patch.object(tr_config, "get_settings", lambda: cfg),
        mock.patch.multiple(
            gateway,
            STORE=store,
            typed_billing_store=lambda _store=None: store,
            spanner_settle_outbox=lambda: outbox,
            _fastpath_front_door=lambda _settings: client,
            _schedule_successful_settle_followups=lambda *_a, **_kw: None,
            _note_leased_refill=lambda *_a, **_kw: None,
            _observe_provider_funding=lambda *_a, **_kw: None,
            _release_user_model_slot_safely=lambda *_a, **_kw: None,
        ),
        mock.patch.multiple(
            settle_outbox_apply,
            STORE=store,
            typed_billing_store=lambda _store=None: store,
            _release_user_model_slot_safely=lambda *_a, **_kw: None,
        ),
        mock.patch.multiple(
            async_settle_handler,
            STORE=store,
            spanner_settle_outbox=lambda: outbox,
            time=fake_time,
        ),
        mock.patch.object(timing, "monotonic", lambda: 0.0),
        mock.patch.object(storage_gcp_io, "time", fake_time),
        mock.patch("trusted_router.services.settle_outbox_drain._resolve_row", lambda *_a, **_kw: None),
        mock.patch("trusted_router.services.settle_outbox_drain.note_refill_after_apply", lambda *_a, **_kw: None),
    ):
        try:
            yield sent, outbox
        finally:
            client.close()


def _auth_input(auth: GatewayAuthorization) -> dict[str, Any]:
    return {
        "id": auth.id,
        "workspace_id": auth.workspace_id,
        "key_hash": auth.key_hash,
        "model_id": auth.model_id,
        "provider": auth.provider,
        "usage_type": str(auth.usage_type),
        "estimated_microdollars": auth.estimated_microdollars,
        "credit_reservation_id": auth.credit_reservation_id,
        "created_at": auth.created_at,
        "requested_model_id": auth.requested_model_id,
        "candidate_model_ids": list(auth.candidate_model_ids),
        "region": auth.region,
        "endpoint_id": auth.endpoint_id,
        "candidate_endpoint_ids": list(auth.candidate_endpoint_ids),
        "tags": dict(auth.tags),
        "app_id": auth.app_id,
        "gateway_request_id": auth.gateway_request_id,
        "stage_d_boot_kid": auth.stage_d_boot_kid,
        "invocation_nonce": auth.invocation_nonce,
        "started_at": auth.started_at,
        "heartbeat_seq": auth.heartbeat_seq,
        "heartbeat_at": auth.heartbeat_at,
        "heartbeat_hash": auth.heartbeat_hash,
        "selected_endpoint_id": auth.selected_endpoint_id,
        "delivered_usage": auth.delivered_usage,
        "fastpath_envelope": auth.fastpath_envelope,
        "fastpath_end_of_life": auth.fastpath_end_of_life,
        "idempotency_key": auth.idempotency_key,
        "idempotency_fingerprint": auth.idempotency_fingerprint,
        "stage_d_reason": auth.stage_d_reason,
        "stage_d_prompt_tokens": auth.stage_d_prompt_tokens,
        "stage_d_max_output_tokens": auth.stage_d_max_output_tokens,
        "pricing_snapshot": auth.pricing_snapshot,
        **({"candidate_tariffs": auth.candidate_tariffs} if auth.candidate_tariffs else {}),
    }


def _pack_case(
    name: str,
    *,
    wire: str,
    inputs: dict[str, Any],
    call: dict[str, Any],
) -> dict[str, Any]:
    assert call["path"] == "/v1/settle", call
    body = call["body"]
    raw_full = base64.b64decode(body["Full"])
    record_text = raw_full.decode("utf-8")
    # One case, one finalize, of the authorization its record is of: each case
    # is packed before another's environment is opened.
    [(finalized_id, finalized, kwargs)] = _finalize_calls
    assert finalized_id == finalized.id == json.loads(record_text)["authorization_id"], (name, finalized_id, finalized.id)
    finalize_by_case[name] = (finalized_id, finalized, kwargs)
    return {
        "name": name,
        "wire": wire,
        "origin": body.get("Origin"),
        "charge": body["Charge"],
        "inputs": inputs,
        "record": record_text,
        "sha256": hashlib.sha256(raw_full).hexdigest(),
    }


def _older_case(
    name: str,
    auth: GatewayAuthorization,
    settle_body: dict[str, Any],
) -> tuple[dict[str, Any], SettleOutboxRow]:
    cfg = _settings()
    payload = {"authorization_id": auth.id, **settle_body}
    with _patched_env(auth, cfg) as (sent, outbox):
        gateway._settle_gateway_authorization(
            GatewaySettleRequest.model_validate(payload),
            success=True,
            settings=cfg,
        )
    [call] = sent
    intent = outbox.rows[(auth.id, "settle")]
    return (
        _pack_case(
            name,
            wire="older",
            inputs={"authorization": _auth_input(auth), "settle_body": payload},
            call=call,
        ),
        intent,
    )


def _drain_case(name: str, auth: GatewayAuthorization, intent: SettleOutboxRow) -> dict[str, Any]:
    """The drain's settle of an intent that the older wire's froze."""
    with _patched_env(auth, _settings()) as (sent, _outbox):
        outcome = settle_outbox_apply.apply_frozen_settle(intent)
        assert outcome == settle_outbox_apply.ApplyOutcome.SETTLED_NOW, outcome
    return _pack_case(
        name,
        wire="drain",
        inputs={
            "authorization": _auth_input(auth),
            "intent_settle_body": json.loads(str(intent.settle_body)),
            "actual_cost_micro": intent.actual_cost_micro,
        },
        call=sent[0],
    )


def _async_payload(auth: GatewayAuthorization) -> tuple[dict[str, Any], Runtime, Settings]:
    cfg = _settings()
    rt = _runtime()
    snapshot_dict = {
        "v": 1,
        "kind": "credits_endpoint",
        "candidates": [
            {
                "endpoint_id": ENDPOINT_CREDITS_ID,
                "provider": PROVIDER_SLUG,
                "model_id": MODEL_ID,
                "usage_type": "Credits",
                "price_history_version": 1,
                "rates": {
                    "input_micro_per_million": 1_000_000,
                    "cached_input_micro_per_million": 500_000,
                    "cache_creation_micro_per_million": 1_250_000,
                    "output_micro_per_million": 2_000_000,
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
    snapshot = billing.parse_snapshot(json.dumps(snapshot_dict))
    observed = billing.Eligibility(route_type="chat.completions", streamed=False)
    projection = snapshot_projection(
        authorization=auth,
        snapshot=snapshot,
        requested=observed,
        runtime=rt,
        settings=cfg,
        now=NOW,
    )
    body = {
        "billing_snapshot": snapshot.model_dump(mode="json"),
        "settlement_ticket": projection["settlement_ticket"],
        "raw_usage": {
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 0,
        },
        "observed": observed.model_dump(),
        "terminal": {
            "v": 1,
            "authorization_id": auth.id,
            "generation_id": generation_id_for_authorization(auth.id),
            "workspace_id": auth.workspace_id,
            "key_id": auth.key_hash,
            "invocation_nonce": auth.invocation_nonce,
            "billing_authority": "local",
            "journal_region": "us-central1",
            "epoch": 1,
            "snapshot_version": 1,
            "snapshot_hash": projection["billing_snapshot_hash"],
            "route_type": "chat.completions",
            "streamed": False,
            "terminal_kind": "settle",
            "selected_endpoint": ENDPOINT_CREDITS_ID,
            "usage": {
                "uncached_input_tokens": 100,
                "total_prompt_tokens": 100,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "reasoning_tokens": 0,
            },
            "charge_micro": 200,
        },
    }
    return body, rt, cfg


def cases() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []

    older_auth = _authorization("gwa-vec-older", app_id="app-vec-1")
    older_body = {
        "actual_input_tokens": 100,
        "actual_output_tokens": 50,
        "request_id": "req-vec-older",
        "finish_reason": "stop",
        "status": "success",
        "streamed": False,
        "elapsed_seconds": 1.5,
        "selected_model": MODEL_ID,
        "selected_endpoint": ENDPOINT_CREDITS_ID,
        "app": "Example App",
        "user": "user-vec-1",
        "session_id": "sess-vec-1",
        "http_referer": "https://app.example.invalid/chat",
        "gateway_request_id": "rlog_0123456789abcdef0123456789abcdef",
        "route_type": "chat.completions",
        "client": {"v": 1, "source": "tr", "sdk": "tr-py", "lang": "python", "os": "linux"},
    }
    older_case, older_intent = _older_case("older_wire_basic", older_auth, older_body)
    result.append(older_case)
    result.append(_drain_case("drain_from_older_wire", older_auth, older_intent))

    sync_auth = _authorization("gwa-vec-sync", app_id="app-vec-sync")
    sync_body, sync_rt, sync_cfg = _async_payload(sync_auth)
    sync_raw = json.dumps(sync_body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    with _patched_env(sync_auth, sync_cfg) as (sent, _outbox):
        resp = async_settle_handler.handle(
            sync_raw, kind="settle", runtime=sync_rt, settings=sync_cfg, started=0.0, synchronous=True,
        )
        assert resp.status_code == 200, resp.body
    result.append(
        _pack_case(
            "sync_wire",
            wire="sync",
            inputs={"authorization": _auth_input(sync_auth), "async_body": sync_body},
            call=sent[0],
        )
    )

    async_auth = _authorization("gwa-vec-async", app_id="app-vec-async")
    async_body, async_rt, async_cfg = _async_payload(async_auth)
    async_raw = json.dumps(async_body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    parsed_async = async_settle_handler.parse(async_raw)
    claims_async = async_settle_handler.verify(parsed_async, async_rt, "settle", NOW)
    amount_async = async_settle_handler.price(parsed_async)
    with _patched_env(async_auth, async_cfg) as (sent, outbox):
        # Made inside the fixture's catalog, as the handler makes it.
        async_row = async_settle_handler.intent(parsed_async, claims_async, amount_async, freeze_provider_name=True)
        resp = async_settle_handler.finish(
            async_row, outbox, surface="combined", origin="async_v1",  # type: ignore[arg-type]
        )
        assert resp.status_code == 200, resp.body
    result.append(
        _pack_case(
            "async_v1_wire",
            wire="async_v1",
            inputs={
                "authorization": _auth_input(async_auth),
                "intent_settle_body": json.loads(str(async_row.settle_body)),
                "actual_cost_micro": async_row.actual_cost_micro,
            },
            call=sent[0],
        )
    )

    with _patched_env(async_auth, async_cfg) as (sent, _outbox):
        outcome = settle_outbox_apply.apply_frozen_settle(async_row)
        assert outcome == settle_outbox_apply.ApplyOutcome.SETTLED_NOW, outcome
    result.append(
        _pack_case(
            "drain_from_async_v1",
            wire="drain",
            inputs={
                "authorization": _auth_input(async_auth),
                "intent_settle_body": json.loads(str(async_row.settle_body)),
                "actual_cost_micro": async_row.actual_cost_micro,
            },
            call=sent[0],
        )
    )

    stream_auth = _authorization(
        "gwa-vec-stream-hb",
        started_at="2026-10-14T12:00:00.250000Z",
        heartbeat_seq=4,
        heartbeat_at="2026-10-14T12:00:02Z",
        heartbeat_hash="ab" * 32,
        selected_endpoint_id=ENDPOINT_CREDITS_ID,
        delivered_usage='{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":40,"output_tokens":20,"price_tier_input_tokens":0,"reasoning_tokens":0}',
        # What Stage D lets a stream in with, and an envelope that says it is one,
        # as the Go tests' stand for one does.
        stage_d_reason="ok",
        stage_d_prompt_tokens=40,
        stage_d_max_output_tokens=30,
        pricing_snapshot=canonical_pricing_snapshot(endpoint_pricing_document([ENDPOINT_CREDITS])),
        fastpath_envelope="ENVELOPE|streams",
    )
    stream_case, _ = _older_case(
        "stream_with_heartbeats",
        stream_auth,
        {
            "actual_input_tokens": 40,
            "actual_output_tokens": 30,
            "request_id": "req-vec-stream",
            "streamed": True,
            "elapsed_seconds": 2.25,
            "first_token_seconds": 0.25,
            "selected_model": MODEL_ID,
            "selected_endpoint": ENDPOINT_CREDITS_ID,
        },
    )
    result.append(stream_case)

    # No lease lets one in (pilot_reason's credit_funded): it is here for how each
    # part of the record is written, and the comparer calls it different.
    byok_auth = _authorization(
        "gwa-vec-byok",
        endpoint_id=ENDPOINT_BYOK_ID,
        candidate_endpoint_ids=[ENDPOINT_BYOK_ID],
    )
    byok_case, _ = _older_case(
        "byok_zero_lease_charge",
        byok_auth,
        {
            "actual_input_tokens": 100,
            "actual_output_tokens": 50,
            "request_id": "req-vec-byok",
            "elapsed_seconds": 1.0,
            "selected_model": MODEL_ID,
            "selected_endpoint": ENDPOINT_BYOK_ID,
        },
    )
    result.append(byok_case)

    zero_case, _ = _older_case(
        "zero_charge_credits",
        _authorization("gwa-vec-zero"),
        {
            "actual_input_tokens": 0,
            "actual_output_tokens": 0,
            "request_id": "req-vec-zero",
            "elapsed_seconds": 0.5,
            "selected_model": MODEL_ID,
            "selected_endpoint": ENDPOINT_CREDITS_ID,
        },
    )
    result.append(zero_case)

    synth_case, _ = _older_case(
        "synthetic_request",
        _authorization("gwa-vec-synth"),
        {
            "actual_input_tokens": 10,
            "actual_output_tokens": 5,
            "request_id": "req-vec-synth",
            "elapsed_seconds": 0.2,
            "metadata": {"trustedrouter_synthetic": "true"},
            "selected_model": MODEL_ID,
            "selected_endpoint": ENDPOINT_CREDITS_ID,
        },
    )
    result.append(synth_case)

    non_ascii_case, _ = _older_case(
        "non_ascii_header_and_tag",
        _authorization(
            "gwa-vec-unicode",
            tags={"city": "Z\u00fcrich", "group": "\u30c1\u30fc\u30e0"},
        ),
        {
            "actual_input_tokens": 12,
            "actual_output_tokens": 8,
            "request_id": "req-vec-unicode",
            "elapsed_seconds": 1.0,
            "app": "Caf\u00e9 \u6771\u4eac \U0001f680",
            "http_referer": "https://app.example.invalid/caf\u00e9",
            "selected_model": MODEL_ID,
            "selected_endpoint": ENDPOINT_CREDITS_ID,
        },
    )
    result.append(non_ascii_case)

    tagged_case, _ = _older_case(
        "tags_and_app_categories",
        _authorization(
            "gwa-vec-tags",
            tags={"tier": "gold", "env": "staging"},
        ),
        {
            "actual_input_tokens": 20,
            "actual_output_tokens": 10,
            "request_id": "req-vec-tags",
            "elapsed_seconds": 0.75,
            "first_token_seconds": 0.15,
            "first_byte_seconds": 0.05,
            "app": "Workbench",
            "app_categories": ["code-gen", "cli"],
            "selected_model": MODEL_ID,
            "selected_endpoint": ENDPOINT_CREDITS_ID,
        },
    )
    result.append(tagged_case)

    cached_case, _ = _older_case(
        "cached_and_reasoning_tokens",
        # As a lease admits one whose prices it does not freeze.
        _authorization("gwa-vec-cached", candidate_tariffs=tariffs([ENDPOINT_CREDITS])),
        {
            "actual_input_tokens": 100,
            "actual_output_tokens": 60,
            "cache_read_input_tokens": 40,
            "cache_creation_input_tokens": 10,
            "reasoning_tokens": 25,
            "request_id": "req-vec-cached",
            "elapsed_seconds": 2.0,
            "selected_model": MODEL_ID,
            "selected_endpoint": ENDPOINT_CREDITS_ID,
        },
    )
    result.append(cached_case)

    minimal_auth = GatewayAuthorization(
        id="gwa-vec-minimal",
        workspace_id="ws-vec-1",
        key_hash="key-vec-1",
        model_id=MODEL_ID,
        provider=PROVIDER_SLUG,
        usage_type=UsageType.CREDITS,
        estimated_microdollars=100,
        credit_reservation_id="res-gwa-vec-minimal",
        created_at=CREATED_AT,
        endpoint_id=ENDPOINT_CREDITS_ID,
        candidate_model_ids=[MODEL_ID],
        candidate_endpoint_ids=[ENDPOINT_CREDITS_ID],
        **_admission("idem-gwa-vec-minimal"),
    )
    minimal_case, _ = _older_case(
        "all_optional_fields_absent",
        minimal_auth,
        {},
    )
    result.append(minimal_case)

    # The two older names for cached tokens are not held to nought: the
    # generation keeps what they say, and its authorization does not.
    negative_case, _ = _older_case(
        "cached_count_below_nought",
        _authorization("gwa-vec-negative"),
        {
            "actual_input_tokens": 100,
            "actual_output_tokens": 50,
            "cached_input_tokens": -2,
            "request_id": "req-vec-negative",
            "elapsed_seconds": 1.5,
            "selected_model": MODEL_ID,
            "selected_endpoint": ENDPOINT_CREDITS_ID,
        },
    )
    result.append(negative_case)

    result.extend(_frozen_cases())

    # A settle that names its model and no endpoint, when the catalog no longer
    # has the endpoint that the request was let in to for it, is served by the
    # model's default one (_select_authorized_endpoint): one for the customer's
    # own key, at no charge, if the catalog has no other.
    for name, auth_id, let_in_to, fallback in (
        ("a_fallback_model_alone", "gwa-vec-fallback", WITHDRAWN_ID, FALLBACK),
        ("a_fallback_to_the_customers_key", "gwa-vec-own-key-fallback",
         f"{OWN_KEY_FALLBACK.model_id}@{PROVIDER_SLUG}/prepaid", OWN_KEY_FALLBACK),
    ):
        auth = _authorization(
            auth_id,
            candidate_model_ids=[MODEL_ID, fallback.model_id],
            candidate_endpoint_ids=[ENDPOINT_CREDITS_ID, let_in_to],
        )
        case, intent = _older_case(name, auth, {
            "actual_input_tokens": 100,
            "actual_output_tokens": 50,
            "request_id": "req-vec-fallback",
            "elapsed_seconds": 1.5,
            "selected_model": fallback.model_id,
        })
        result.append(case)
        result.append(_drain_case(f"drain_of_{name}", auth, intent))
    return result


def _frozen_cases() -> list[dict[str, Any]]:
    """A settle of each request that is no stream and has its prices frozen on its
    row: each reason's document, at an endpoint that Python bills by it."""
    terms = {"context": 128_000, "limit": None, "tools": False}
    tokens = {"actual_input_tokens": 100, "actual_output_tokens": 50}
    cases = []
    for name, endpoint, reason, own, usage in (
        ("a_fetch", FETCH, stage_d.FETCH_SNAPSHOT_REASON, {"fetch_upstream_cost_microdollars": 750},
         {"route_type": FETCH_ROUTE_TYPE}),
        ("estimated_usage", ESTIMATED, stage_d.ESTIMATED_USAGE_SNAPSHOT_REASON, {}, tokens),
        ("speech", SPEECH, stage_d.SPEECH_SNAPSHOT_REASON, {}, {**tokens, "route_type": "audio.speech"}),
        ("a_transcription", TRANSCRIPTION, stage_d.TRANSCRIPTION_SNAPSHOT_REASON, {},
         {**tokens, "route_type": "audio.transcriptions"}),
        ("a_quote", QUOTE, featherless_on_demand.SNAPSHOT_REASON, {"featherless": terms}, tokens),
        ("leased_not_streaming", ENDPOINT_CREDITS, stage_d.NOT_STREAMING_SNAPSHOT_REASON, {},
         {**tokens, "streamed": False}),
        ("leased_messages_non_stream", ENDPOINT_CREDITS, stage_d.MESSAGES_SNAPSHOT_REASON, {},
         {**tokens, "route_type": "messages", "streamed": False}),
        ("leased_messages_stream", ENDPOINT_CREDITS, stage_d.MESSAGES_SNAPSHOT_REASON, {},
         {**tokens, "route_type": "messages", "streamed": True}),
    ):
        prices = canonical_pricing_snapshot({**endpoint_pricing_document([endpoint]), **own})
        case, _ = _older_case(name, _authorization(
            f"gwa-vec-{name.replace('_', '-')}", model_id=endpoint.model_id, provider=endpoint.provider,
            requested_model_id=endpoint.model_id, candidate_model_ids=[endpoint.model_id], endpoint_id=endpoint.id,
            candidate_endpoint_ids=[endpoint.id], stage_d_reason=reason, pricing_snapshot=prices,
            **({"heartbeat_seq": 0, "stage_d_prompt_tokens": 40, "stage_d_max_output_tokens": 30}
               if reason in stage_d.LEASED_SNAPSHOT_REASONS else {}),
            # A fetch is let in for what it costs, at the most too.
            **({"estimated_microdollars": 792} if endpoint is FETCH else {}),
        ), {
            **usage, "request_id": f"req-vec-{name}", "elapsed_seconds": 1.0,
            "selected_model": endpoint.model_id, "selected_endpoint": endpoint.id,
        })
        cases.append(case)
    return cases


def render() -> str:
    """One JSON case per line so a diff shows only the cases that changed."""
    lines = [json.dumps(case, sort_keys=True, separators=(",", ":")) for case in cases()]
    return "[\n" + ",\n".join(lines) + "\n]\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
