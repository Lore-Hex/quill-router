"""Golden edge heartbeat canonical hashes and pre-owner verdicts, run through
Python's real heartbeat handler and pure evaluators.

Six suites are written into ``fastpath/testdata/edge_heartbeats_v1.json``:

1. ``hash_cases``: wire JSON bodies passed through ``GatewayHeartbeatRequest``,
   recording Python's canonical JSON (``model_dump(exclude_none=True)``, sorted
   keys, compact ASCII), SHA-256 digest (``fastpath_heartbeat.heartbeat_digest``)
   and ``canonical_counts()``, plus shapes that ``edgeheartbeat.ParseRequest``
   must reject.
2. ``verdict_cases``: full pre-owner heartbeats run through Python's real
   ``gateway.heartbeat_gateway`` with a real ``read_gateway_authorization``
   reader, real Ed25519 boot signatures, real catalog endpoints (and retired
   endpoints absent from the catalog), and a stubbed front door. Accepts record
   ``running_micro``, ``cap_micro``, ``clamped_running`` (asserted equal to what
   Python sent the front door), and ``canonical_hash``; refusals record exact
   HTTP status, refusal reason, and ``X-TR-Heartbeat-Refusal-By``.
3. ``pure_cases``: direct ``evaluate_heartbeat_pure`` cases covering fee layers
   (receipt fee and app markup), legacy non-billing-snapshot cohorts, speech
   snapshot models, missing limits/snapshots, and legacy endpoint ids that fall
   back to the row's provider and model.
4. ``row_cases``: Spanner authorization rows passed through Python's real
   ``read_gateway_authorization`` reader to hold Go's ``edgeheartbeat.ParseRow``
   to Python's strict open and settled row validation.
5. ``pass_cases``: pre-owner pass causes (unread boot, unchecked boot, unleased
   usage overflow) that Go must pass through without counting a difference.
6. ``stream_cases``: whole multi-heartbeat streams run through Python's real
   ``gateway.heartbeat_gateway`` against a stateful owner, covering growing
   usage, replays, sequence gaps, endpoint mismatches, and hitting the cap part
   way through an open second-marked stream.

``tests/test_fastpath_edge_heartbeat_vectors.py`` holds
``fastpath/testdata/edge_heartbeats_v1.json`` to this script.

    uv run python scripts/fastpath/edge_heartbeat_vectors.py
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from google.cloud.spanner_v1 import param_types
from pydantic import ValidationError
from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import trusted_router.catalog as catalog  # noqa: E402
import trusted_router.storage_gcp_io as storage_gcp_io  # noqa: E402
import trusted_router.storage_gcp_request_records as request_records  # noqa: E402
from trusted_router import config as tr_config  # noqa: E402
from trusted_router.catalog_data import ModelEndpoint, PriceTier  # noqa: E402
from trusted_router.config import Settings  # noqa: E402
from trusted_router.gateway_boot import GatewayBoot, boot_auth_digest  # noqa: E402
from trusted_router.receipt_keys import b64url_encode  # noqa: E402
from trusted_router.routes.internal import gateway  # noqa: E402
from trusted_router.schemas import GatewayAuthorizeRequest, GatewayHeartbeatRequest  # noqa: E402
from trusted_router.services import fastpath_frontdoor as fd  # noqa: E402
from trusted_router.services import fastpath_heartbeat as fh  # noqa: E402
from trusted_router.stage_d import (  # noqa: E402
    MESSAGES_SNAPSHOT_REASON,
    NOT_STREAMING_SNAPSHOT_REASON,
    canonical_pricing_snapshot,
    endpoint_pricing_document,
)
from trusted_router.storage_gcp_request_records import (  # noqa: E402
    AUTHORIZATION_READ_TYPED_COLUMNS,
    AuthorizationDataError,
    _authorization_payload_json,
    read_gateway_authorization,
)
from trusted_router.storage_gcp_stage_d import evaluate_heartbeat_pure  # noqa: E402
from trusted_router.storage_models import (  # noqa: E402
    GatewayAuthorization,
    generation_id_for_authorization,
)
from trusted_router.types import UsageType  # noqa: E402

OUTPUT = ROOT / "fastpath" / "testdata" / "edge_heartbeats_v1.json"
GENERATOR = "scripts/fastpath/edge_heartbeat_vectors.py"

WORKSPACE_ID = "ws-made-up"
KEY_HASH = "key-made-up"
BOOT_KID = "boot-made-up"
OTHER_BOOT_KID = "boot-made-up-other"
LEASE_ID = "lease-made-up"
ENVELOPE = "ENVELOPE|hb-vectors"
CREATED_AT = "2026-10-14T12:00:00Z"
END_OF_LIFE = "2026-10-14T14:00:00Z"
STARTED_AT_MS = 1791979200000
DEADLINE = "2026-10-14T12:05:00.123456789Z"
DEADLINE_ABOVE_HALF_MS = "2026-10-14T12:05:00.456789123Z"
# Headers added per request by HTTP servers (not the ASGI app) that vary with wall clock.
OMITTED_RESPONSE_HEADERS: tuple[str, ...] = ("date",)
INTERNAL_TOKEN = "internal-token-made-up"  # noqa: S105 - synthetic test token
DOOR_ADDR = "old-a.internal:8080"

BOOT_SEED = bytes.fromhex("33" * 32)
OTHER_BOOT_SEED = bytes.fromhex("44" * 32)

MAX_INT64 = (1 << 63) - 1
MAX_STARTED_AT_MS = 253402300799999
FRONT_DOOR_HANG_GUARD_SECONDS = 60.0


def _fixed_clock() -> float:
    return 0.0


class _SyncFrontDoorClient(fd.FrontDoorClient):
    """Run mock front-door calls inline without daemon-thread scheduling or
    real wall-clock waits so a slow machine can never turn a case into 503."""

    def _call(
        self,
        path: str,
        body: dict[str, Any],
        *,
        permits: threading.BoundedSemaphore | None = None,
        unserved_ok: bool = False,
        deadline: float | None = None,
        strict_json: bool = False,
        budget: fd.CallersBudget | None = None,
    ) -> dict[str, Any] | None:
        pool = permits if permits is not None else self._permits
        if not pool.acquire(blocking=False):
            return None
        try:
            if deadline is None:
                deadline = self._clock() + self._budget
            if min(deadline - self._clock(), self._budget) <= 0:
                return None
            try:
                return self._call_within(path, body, deadline, unserved_ok, strict_json, budget)
            except Exception:  # noqa: BLE001 - matches FrontDoorClient._call boundary
                fd.logger.exception("fastpath %s failed", path)
                return None
        finally:
            pool.release()


OPENAI_PROVIDER = "openai"
OPENAI_MODEL = "openai/gpt-made-up"
OPENAI_ENDPOINT = f"{OPENAI_MODEL}@{OPENAI_PROVIDER}/prepaid"

ANTHROPIC_PROVIDER = "anthropic"
ANTHROPIC_MODEL = "anthropic/claude-made-up"
ANTHROPIC_ENDPOINT = f"{ANTHROPIC_MODEL}@{ANTHROPIC_PROVIDER}/prepaid"

AZURE_PROVIDER = "azure"
AZURE_CLAUDE_OPUS_MODEL = "anthropic/claude-opus-5.6"
AZURE_CLAUDE_OPUS_ENDPOINT = f"{AZURE_CLAUDE_OPUS_MODEL}@{AZURE_PROVIDER}/prepaid"

AZURE_CLAUDE_SONNET_MODEL = "anthropic/claude-sonnet-5.6"
AZURE_CLAUDE_SONNET_ENDPOINT = f"{AZURE_CLAUDE_SONNET_MODEL}@{AZURE_PROVIDER}/prepaid"

AZURE_CLAUDE_OTHER_MODEL = "anthropic/claude-other-made-up"
AZURE_CLAUDE_OTHER_ENDPOINT = f"{AZURE_CLAUDE_OTHER_MODEL}@{AZURE_PROVIDER}/prepaid"

AZURE_OPENAI_MODEL = "openai/gpt-azure-made-up"
AZURE_OPENAI_ENDPOINT = f"{AZURE_OPENAI_MODEL}@{AZURE_PROVIDER}/prepaid"

BEDROCK_PROVIDER = "amazon-bedrock"
BEDROCK_CLAUDE_MODEL = "anthropic/claude-bedrock-made-up"
BEDROCK_CLAUDE_ENDPOINT = f"{BEDROCK_CLAUDE_MODEL}@{BEDROCK_PROVIDER}/prepaid"

BEDROCK_META_MODEL = "meta-llama/llama-bedrock-made-up"
BEDROCK_META_ENDPOINT = f"{BEDROCK_META_MODEL}@{BEDROCK_PROVIDER}/prepaid"

VERTEX_PROVIDER = "google-vertex"
VERTEX_CLAUDE_MODEL = "anthropic/claude-vertex-made-up"
VERTEX_CLAUDE_ENDPOINT = f"{VERTEX_CLAUDE_MODEL}@{VERTEX_PROVIDER}/prepaid"

VERTEX_GEMINI_MODEL = "google/gemini-vertex-made-up"
VERTEX_GEMINI_ENDPOINT = f"{VERTEX_GEMINI_MODEL}@{VERTEX_PROVIDER}/prepaid"

AT_MODEL = "other-lab/model@v2"
AT_PROVIDER = "other-provider"
AT_ENDPOINT = f"{AT_MODEL}@{AT_PROVIDER}/prepaid"

FUGU_PROVIDER = "sakana"
FUGU_MODEL = "sakana-ai/fugu-ultra-v1.1"
FUGU_ENDPOINT = f"{FUGU_MODEL}@{FUGU_PROVIDER}/prepaid"


def _endpoint(
    model_id: str,
    provider: str,
    *,
    prompt_rate: int = 1_000_000,
    completion_rate: int = 2_000_000,
    request_fee: int = 0,
    tiers: tuple[PriceTier, ...] = (),
) -> ModelEndpoint:
    return ModelEndpoint(
        id=f"{model_id}@{provider}/prepaid",
        model_id=model_id,
        provider=provider,
        usage_type=UsageType.CREDITS,
        context_length=128_000,
        prompt_price_microdollars_per_million_tokens=prompt_rate,
        completion_price_microdollars_per_million_tokens=completion_rate,
        published_prompt_price_microdollars_per_million_tokens=prompt_rate,
        published_completion_price_microdollars_per_million_tokens=completion_rate,
        request_price_microdollars=request_fee,
        price_tiers=tiers,
        published_price_tiers=tiers,
    )


OPENAI_EP = _endpoint(OPENAI_MODEL, OPENAI_PROVIDER, prompt_rate=1_000_000, completion_rate=2_000_000)
ANTHROPIC_EP = _endpoint(ANTHROPIC_MODEL, ANTHROPIC_PROVIDER, prompt_rate=3_000_000, completion_rate=15_000_000)
AZURE_CLAUDE_OPUS_EP = _endpoint(
    AZURE_CLAUDE_OPUS_MODEL, AZURE_PROVIDER, prompt_rate=3_000_000, completion_rate=15_000_000
)
AZURE_CLAUDE_SONNET_EP = _endpoint(
    AZURE_CLAUDE_SONNET_MODEL, AZURE_PROVIDER, prompt_rate=3_000_000, completion_rate=15_000_000
)
AZURE_CLAUDE_OTHER_EP = _endpoint(
    AZURE_CLAUDE_OTHER_MODEL, AZURE_PROVIDER, prompt_rate=3_000_000, completion_rate=15_000_000
)
AZURE_OPENAI_EP = _endpoint(
    AZURE_OPENAI_MODEL, AZURE_PROVIDER, prompt_rate=1_000_000, completion_rate=2_000_000
)
BEDROCK_CLAUDE_EP = _endpoint(
    BEDROCK_CLAUDE_MODEL, BEDROCK_PROVIDER, prompt_rate=3_000_000, completion_rate=15_000_000
)
BEDROCK_META_EP = _endpoint(
    BEDROCK_META_MODEL, BEDROCK_PROVIDER, prompt_rate=1_000_000, completion_rate=2_000_000
)
VERTEX_CLAUDE_EP = _endpoint(
    VERTEX_CLAUDE_MODEL, VERTEX_PROVIDER, prompt_rate=3_000_000, completion_rate=15_000_000
)
VERTEX_GEMINI_EP = _endpoint(
    VERTEX_GEMINI_MODEL, VERTEX_PROVIDER, prompt_rate=1_000_000, completion_rate=2_000_000
)
AT_EP = _endpoint(AT_MODEL, AT_PROVIDER, prompt_rate=1_500_000, completion_rate=3_000_000)
FREE_EP = _endpoint(OPENAI_MODEL, OPENAI_PROVIDER, prompt_rate=0, completion_rate=0)
TINY_EP = _endpoint(OPENAI_MODEL, OPENAI_PROVIDER, prompt_rate=1, completion_rate=0)
HALF_UP_EP = _endpoint(OPENAI_MODEL, OPENAI_PROVIDER, prompt_rate=1, completion_rate=1)
REQ_FEE_EP = _endpoint(OPENAI_MODEL, OPENAI_PROVIDER, prompt_rate=1_000_000, completion_rate=2_000_000, request_fee=25)
TIERED_TIERS = (
    PriceTier(
        max_prompt_tokens=100,
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=2_000_000,
        prompt_cached_price_microdollars_per_million_tokens=500_000,
    ),
    PriceTier(
        max_prompt_tokens=None,
        prompt_price_microdollars_per_million_tokens=4_000_000,
        completion_price_microdollars_per_million_tokens=8_000_000,
        prompt_cached_price_microdollars_per_million_tokens=2_000_000,
    ),
)
TIERED_OPENAI_EP = _endpoint(
    OPENAI_MODEL, OPENAI_PROVIDER, prompt_rate=1_000_000, completion_rate=2_000_000, tiers=TIERED_TIERS
)
TIERED_CLAUDE_EP = _endpoint(
    ANTHROPIC_MODEL, ANTHROPIC_PROVIDER, prompt_rate=1_000_000, completion_rate=2_000_000, tiers=TIERED_TIERS
)
FUGU_EP = _endpoint(
    FUGU_MODEL, FUGU_PROVIDER, prompt_rate=1_000_000, completion_rate=2_000_000, tiers=TIERED_TIERS
)


def _boot_pair(seed: bytes, kid: str, *, verified: bool = True, digest: str = "sha256:" + "1" * 64) -> tuple[
    Ed25519PrivateKey, GatewayBoot
]:
    private = Ed25519PrivateKey.from_private_bytes(seed)
    public_raw = private.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    boot = GatewayBoot(
        kid=kid,
        jwk={"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(public_raw)},
        approved=True,
        verified=verified,
        image_digest=digest,
        attestation_kind="gcp_confidential_space",
        registered_at=CREATED_AT,
        declares_usage_heartbeat=True,
    )
    return private, boot


def _boot_header(private: Ed25519PrivateKey, kid: str, body: bytes) -> str:
    sig = b64url_encode(private.sign(boot_auth_digest("POST", "/internal/gateway/heartbeat", body)))
    return f"kid={kid},sig={sig}"


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "environment": "test",
        "service_surface": "combined",
        "sentry_dsn": None,
        "rate_limit_enabled": False,
        "internal_gateway_token": INTERNAL_TOKEN,
        "stage_d_eligibility_enabled": True,
        "stage_d_heartbeat_enabled": True,
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": WORKSPACE_ID,
        "fastpath_heartbeat_fields": True,
        "fastpath_heartbeat_rules": True,
        "fastpath_full_record": True,
        "fastpath_marked_settles": True,
        "fastpath_settle_followups": True,
        "fastpath_marked_heartbeats": True,
    }
    values.update(overrides)
    clean_env = {name: value for name, value in os.environ.items() if not name.upper().startswith("TR_")}
    with (
        mock.patch.dict(os.environ, clean_env, clear=True),
        mock.patch.object(tr_config, "_running_under_pytest", lambda: True),
    ):
        return Settings(**values)


def _fingerprint(auth_id: str, model_id: str) -> str:
    req, _ = gateway._gateway_authorize_body(
        GatewayAuthorizeRequest(
            model=model_id,
            estimated_input_tokens=100,
            max_output_tokens=50,
            api_key_hash=KEY_HASH,
        )
    )
    return gateway._gateway_authorize_fingerprint(
        workspace_id=WORKSPACE_ID,
        key_hash=KEY_HASH,
        body=req,
        idempotency_key=f"idem-{auth_id}",
    )


def _auth(
    auth_id: str,
    *,
    endpoints: list[ModelEndpoint] | None = None,
    estimated_microdollars: int = 1_000,
    prompt_tokens: int = 100,
    max_output_tokens: int = 50,
    settled: bool = False,
    **overrides: Any,
) -> GatewayAuthorization:
    eps = endpoints if endpoints is not None else [OPENAI_EP]
    first = eps[0]
    doc = endpoint_pricing_document(eps)
    values: dict[str, Any] = {
        "id": auth_id,
        "workspace_id": WORKSPACE_ID,
        "key_hash": KEY_HASH,
        "model_id": first.model_id,
        "provider": first.provider,
        "usage_type": UsageType.CREDITS,
        "estimated_microdollars": estimated_microdollars,
        "credit_reservation_id": f"res-{auth_id}",
        "settled": settled,
        "created_at": CREATED_AT,
        "requested_model_id": None,
        "candidate_model_ids": [ep.model_id for ep in eps],
        "region": None,
        "endpoint_id": first.id,
        "candidate_endpoint_ids": [ep.id for ep in eps],
        "idempotency_key": f"idem-{auth_id}",
        "idempotency_fingerprint": _fingerprint(auth_id, first.model_id),
        "invocation_nonce": f"nonce-{auth_id}",
        "stage_d_boot_kid": BOOT_KID,
        "stage_d_reason": "ok",
        "stage_d_prompt_tokens": prompt_tokens,
        "stage_d_max_output_tokens": max_output_tokens,
        "pricing_snapshot": canonical_pricing_snapshot(doc),
        "fastpath_envelope": ENVELOPE,
        "fastpath_end_of_life": END_OF_LIFE,
        "heartbeat_seq": 0,
        "lease_mark": "settle,hb",
        "lease_id": LEASE_ID,
    }
    if settled:
        values.update(
            {
                "finalization_outcome": "settled",
                "finalized_cost_microdollars": 120,
                "finalized_generation_id": generation_id_for_authorization(auth_id),
                "finalized_usage_type": UsageType.CREDITS,
                "finalized_region": None,
                "finalized_model_id": first.model_id,
                "finalized_provider": first.provider,
                "finalized_input_tokens": 100,
                "finalized_output_tokens": 10,
                "finalized_reasoning_tokens": 0,
                "finalized_cached_input_tokens": 0,
            }
        )
    values.update(overrides)
    return GatewayAuthorization(**values)


def _dt_or_none(value: str | None) -> dt.datetime | None:
    if value is None:
        return None
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _db_row_tuple(
    auth: GatewayAuthorization,
    *,
    payload_override: str | None = None,
    typed_overrides: dict[str, Any] | None = None,
) -> tuple[Any, ...]:
    created_dt = dt.datetime.fromisoformat(CREATED_AT.replace("Z", "+00:00"))
    payload = _authorization_payload_json(auth) if payload_override is None else payload_override
    typed: dict[str, Any] = {
        "idempotency_fingerprint": auth.idempotency_fingerprint,
        "finalization_outcome": auth.finalization_outcome,
        "finalized_cost_microdollars": auth.finalized_cost_microdollars,
        "started_at": _dt_or_none(auth.started_at),
        "heartbeat_seq": auth.heartbeat_seq,
        "heartbeat_at": _dt_or_none(auth.heartbeat_at),
        "heartbeat_hash": auth.heartbeat_hash,
        "selected_endpoint_id": auth.selected_endpoint_id,
        "delivered_usage": auth.delivered_usage,
        "pricing_snapshot": auth.pricing_snapshot,
        "stage_d_boot_kid": auth.stage_d_boot_kid,
        "invocation_nonce": auth.invocation_nonce,
        "gateway_request_id": auth.gateway_request_id,
        "zero_reap_at": _dt_or_none(auth.zero_reap_at),
        "finalized_generation_id": auth.finalized_generation_id if auth.zero_reap_at is not None else None,
        "lease_mark": auth.lease_mark,
        "lease_id": auth.lease_id,
    }
    if typed_overrides:
        typed.update(typed_overrides)
    return (
        auth.id,
        auth.workspace_id,
        auth.key_hash,
        auth.credit_reservation_id,
        auth.model_id,
        auth.provider,
        str(auth.usage_type),
        int(auth.estimated_microdollars),
        bool(auth.settled),
        created_dt,
        payload,
        *[typed[name] for name in AUTHORIZATION_READ_TYPED_COLUMNS],
    )


def _iso_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")
    return str(value)


def _serialize_row(row_tuple: tuple[Any, ...]) -> dict[str, Any]:
    (
        auth_id, workspace_id, key_hash, reservation_id, model_id, provider,
        usage_type, estimated_microdollars, settled, created_at, payload, *typed_values,
    ) = row_tuple
    typed = dict(zip(AUTHORIZATION_READ_TYPED_COLUMNS, typed_values, strict=True))
    return {
        "authorization_id": auth_id,
        "workspace_id": workspace_id,
        "key_hash": key_hash,
        "reservation_id": reservation_id,
        "model_id": model_id,
        "provider": provider,
        "usage_type": usage_type,
        "estimated_microdollars": estimated_microdollars,
        "settled": settled,
        "created_at": _iso_or_none(created_at),
        "payload": payload,
        "idempotency_fingerprint": typed["idempotency_fingerprint"],
        "finalization_outcome": typed["finalization_outcome"],
        "finalized_cost_microdollars": typed["finalized_cost_microdollars"],
        "started_at": _iso_or_none(typed["started_at"]),
        "heartbeat_seq": typed["heartbeat_seq"],
        "heartbeat_at": _iso_or_none(typed["heartbeat_at"]),
        "heartbeat_hash": typed["heartbeat_hash"],
        "selected_endpoint_id": typed["selected_endpoint_id"],
        "delivered_usage": typed["delivered_usage"],
        "pricing_snapshot": typed["pricing_snapshot"],
        "stage_d_boot_kid": typed["stage_d_boot_kid"],
        "invocation_nonce": typed["invocation_nonce"],
        "gateway_request_id": typed["gateway_request_id"],
        "zero_reap_at": _iso_or_none(typed["zero_reap_at"]),
        "finalized_generation_id": typed["finalized_generation_id"],
        "lease_mark": typed["lease_mark"],
        "lease_id": typed["lease_id"],
    }


class _RowReader:
    def __init__(self, rows: dict[str, tuple[Any, ...]]) -> None:
        self._rows = rows

    def execute_sql(self, _sql: str, *, params: dict[str, Any], param_types: Any = None) -> list[tuple[Any, ...]]:
        row = self._rows.get(str(params["authorization_id"]))
        return [row] if row is not None else []


class _FakeStore:
    def __init__(
        self,
        rows: dict[str, tuple[Any, ...]],
        boots: dict[str, GatewayBoot],
        *,
        typed_records: bool = True,
    ) -> None:
        self._reader = _RowReader(rows)
        self._boots = boots
        self.request_record_write_mode = "typed" if typed_records else "legacy"

    def get_gateway_authorization(self, authorization_id: str) -> GatewayAuthorization | None:
        return read_gateway_authorization(self._reader, param_types, authorization_id)

    def get_gateway_boot(self, kid: str) -> GatewayBoot | None:
        return self._boots.get(kid)

    def heartbeat_gateway_typed(self, **_kwargs: Any) -> Any:
        raise AssertionError("second-marked heartbeat must not call heartbeat_gateway_typed")


def _starlette_request(raw_body: bytes, boot_headers: list[str]) -> Request:
    raw_headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"x-trustedrouter-internal-token", INTERNAL_TOKEN.encode("ascii")),
    ]
    for hdr in boot_headers:
        raw_headers.append((b"x-tr-boot-auth", hdr.encode("latin-1")))
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": raw_body, "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/internal/gateway/heartbeat",
        "raw_path": b"/internal/gateway/heartbeat",
        "query_string": b"",
        "headers": raw_headers,
    }
    return Request(scope, receive)


@contextmanager
def _patched_catalog(endpoints: list[ModelEndpoint]) -> Iterator[None]:
    by_id = {ep.id: ep for ep in endpoints}
    with (
        mock.patch.object(catalog, "MODEL_ENDPOINTS", by_id),
        mock.patch.object(request_records, "param_types", param_types, create=True),
        mock.patch.object(storage_gcp_io, "spanner_rpc_budget", lambda _s: (lambda fn: fn)),
    ):
        yield


def _build_hash_cases() -> list[dict[str, Any]]:
    base_req: dict[str, Any] = {
        "authorization_id": "gwa-hash-made-up",
        "seq": 1,
        "started_at_ms": STARTED_AT_MS,
        "selected_endpoint_id": OPENAI_ENDPOINT,
        "usage": {"input_tokens": 100, "output_tokens": 20},
        "elapsed_ms": 500,
        "stream": True,
    }

    def accept_case(name: str, wire_json: str) -> dict[str, Any]:
        model = GatewayHeartbeatRequest.model_validate_json(wire_json)
        canonical = json.dumps(
            model.model_dump(exclude_none=True),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest_hex = fh.heartbeat_digest(canonical).hex()
        counts = model.usage.canonical_counts()
        return {
            "name": name,
            "wire_json": wire_json,
            "accept": True,
            "authorization_id": model.authorization_id,
            "selected_endpoint_id": model.selected_endpoint_id,
            "canonical_json": canonical.decode("ascii"),
            "sha256": digest_hex,
            "canonical_counts": {k: str(v) for k, v in counts.items()},
        }

    def reject_case(name: str, wire_json: str, *, pydantic_accepts: bool = False) -> dict[str, Any]:
        if not pydantic_accepts:
            try:
                GatewayHeartbeatRequest.model_validate_json(wire_json)
            except ValidationError:
                pass
            else:
                raise AssertionError(f"expected Pydantic to reject {name}")
        return {
            "name": name,
            "wire_json": wire_json,
            "accept": False,
        }

    cases: list[dict[str, Any]] = []
    cases.append(accept_case("minimal_empty_usage", json.dumps({**base_req, "usage": {}})))
    cases.append(accept_case("only_input_output", json.dumps(base_req)))
    cases.append(accept_case("all_eight_usage_fields", json.dumps({
        **base_req,
        "usage": {
            "actual_input_tokens": 111,
            "actual_output_tokens": 22,
            "input_tokens": 100,
            "output_tokens": 10,
            "cache_read_input_tokens": 30,
            "cache_creation_input_tokens": 40,
            "price_tier_input_tokens": 50,
            "reasoning_tokens": 5,
        },
    })))
    cases.append(accept_case("actual_zero_overrides_nonzero", json.dumps({
        **base_req,
        "usage": {
            "actual_input_tokens": 0,
            "actual_output_tokens": 0,
            "input_tokens": 100,
            "output_tokens": 20,
        },
    })))
    cases.append(accept_case("null_usage_fields_dropped", json.dumps({
        **base_req,
        "usage": {
            "actual_input_tokens": None,
            "actual_output_tokens": None,
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_input_tokens": None,
            "cache_creation_input_tokens": None,
            "price_tier_input_tokens": None,
            "reasoning_tokens": None,
        },
    })))
    # Verify null usage fields hash identically to absent fields.
    assert cases[-1]["sha256"] == cases[1]["sha256"]

    for field_name in (
        "actual_input_tokens",
        "actual_output_tokens",
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "price_tier_input_tokens",
        "reasoning_tokens",
    ):
        cases.append(accept_case(f"single_usage_{field_name}", json.dumps({**base_req, "usage": {field_name: 7}})))

    cases.append(accept_case(
        "unsorted_keys_and_pretty_whitespace",
        '{\n  "stream" : true ,\n  "elapsed_ms" : 500 ,\n  "usage" : { "output_tokens" : 20 , "input_tokens" : 100 } ,\n'
        f'  "selected_endpoint_id" : "{OPENAI_ENDPOINT}" ,\n  "started_at_ms" : {STARTED_AT_MS} ,\n'
        '  "seq" : 1 ,\n  "authorization_id" : "gwa-hash-made-up"\n}\n',
    ))
    assert cases[-1]["sha256"] == cases[1]["sha256"]

    cases.append(accept_case("trimmed_ascii_and_unicode_spaces", json.dumps({
        **base_req,
        "authorization_id": " \t\u00a0gwa-hash-made-up\u3000\n",
        "selected_endpoint_id": f"\u2000{OPENAI_ENDPOINT}\u202f ",
    })))
    assert cases[-1]["sha256"] == cases[1]["sha256"]

    cases.append(accept_case("non_ascii_escaped_ids", json.dumps({
        **base_req,
        "authorization_id": "gwa-caf\u00e9-\U0001f680",
        "selected_endpoint_id": "mod\u00e9l@prov/prepaid",
    }, ensure_ascii=False)))

    cases.append(accept_case("large_integers", json.dumps({
        **base_req,
        "seq": MAX_INT64 + 1,
        "started_at_ms": MAX_STARTED_AT_MS + 1,
        "elapsed_ms": 1 << 64,
        "usage": {"output_tokens": 1 << 63, "reasoning_tokens": (1 << 64) + 5},
    })))
    cases.append(accept_case("stream_false", json.dumps({**base_req, "stream": False})))
    cases.append(accept_case("id_128_ascii_runes", json.dumps({
        **base_req,
        "authorization_id": "a" * 128,
        "selected_endpoint_id": "e" * 128,
    })))
    cases.append(accept_case("id_128_multibyte_runes", json.dumps({
        **base_req,
        "authorization_id": "\u00e9" * 128,
        "selected_endpoint_id": "\U0001f680" * 128,
    }, ensure_ascii=False)))

    # Rejected wire shapes (Pydantic rejections plus strict-JSON rejections that
    # Go passes through rather than coercing).
    cases.append(reject_case("reject_empty_body", ""))
    cases.append(reject_case("reject_not_object", "[]"))
    for missing in (
        "authorization_id", "seq", "started_at_ms", "selected_endpoint_id", "usage", "elapsed_ms", "stream",
    ):
        trimmed = {k: v for k, v in base_req.items() if k != missing}
        cases.append(reject_case(f"reject_missing_{missing}", json.dumps(trimmed)))
    cases.append(reject_case("reject_extra_top_field", json.dumps({**base_req, "extra": 1})))
    cases.append(reject_case("reject_extra_usage_field", json.dumps({**base_req, "usage": {"unknown": 1}})))
    cases.append(reject_case("reject_seq_zero", json.dumps({**base_req, "seq": 0})))
    cases.append(reject_case("reject_seq_negative", json.dumps({**base_req, "seq": -1})))
    cases.append(reject_case("reject_started_at_negative", json.dumps({**base_req, "started_at_ms": -1})))
    cases.append(reject_case("reject_elapsed_negative", json.dumps({**base_req, "elapsed_ms": -1})))
    cases.append(reject_case("reject_usage_negative", json.dumps({**base_req, "usage": {"input_tokens": -1}})))
    cases.append(reject_case("reject_empty_auth_id", json.dumps({**base_req, "authorization_id": ""})))
    cases.append(reject_case("reject_whitespace_auth_id", json.dumps({**base_req, "authorization_id": " \t\u00a0 "})))
    cases.append(reject_case("reject_auth_id_129_runes", json.dumps({**base_req, "authorization_id": "a" * 129})))
    cases.append(reject_case("reject_endpoint_129_runes", json.dumps({**base_req, "selected_endpoint_id": "e" * 129})))
    cases.append(reject_case("reject_usage_not_object", json.dumps({**base_req, "usage": []})))
    # Strict-JSON rejections that non-strict Pydantic would coerce: Go passes
    # these through rather than guessing coercion.
    cases.append(reject_case("reject_lax_seq_string", json.dumps({**base_req, "seq": "1"}), pydantic_accepts=True))
    cases.append(reject_case("reject_lax_seq_float", json.dumps({**base_req, "seq": 1.0}), pydantic_accepts=True))
    cases.append(reject_case("reject_lax_stream_int", json.dumps({**base_req, "stream": 1}), pydantic_accepts=True))
    cases.append(reject_case(
        "reject_duplicate_key",
        '{"authorization_id":"gwa-hash-made-up","authorization_id":"gwa-hash-made-up","seq":1,'
        f'"started_at_ms":{STARTED_AT_MS},"selected_endpoint_id":"{OPENAI_ENDPOINT}",'
        '"usage":{},"elapsed_ms":0,"stream":true}',
        pydantic_accepts=True,
    ))
    return cases


def _create_app(settings: Settings) -> Any:
    if "trusted_router.main" in sys.modules:
        return sys.modules["trusted_router.main"].create_app(
            settings, configure_store_arg=False, init_observability=False,
        )
    clean_env = {name: value for name, value in os.environ.items() if not name.upper().startswith("TR_")}
    clean_env["TR_ENVIRONMENT"] = "test"
    clean_env["TR_STORAGE_BACKEND"] = "memory"
    with (
        mock.patch.dict(os.environ, clean_env, clear=True),
        mock.patch.object(tr_config, "_running_under_pytest", lambda: True),
    ):
        from trusted_router.main import create_app

    return create_app(settings, configure_store_arg=False, init_observability=False)


class _App:
    """The real FastAPI app over httpx's ASGI transport with all HTTP middleware
    enabled, driven by one event loop and no lifespan."""

    _loop = asyncio.new_event_loop()

    def __init__(self, settings: Settings) -> None:
        app = _create_app(settings)
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        )

    def post(self, path: str, *, content: bytes, headers: list[tuple[bytes, bytes]]) -> httpx.Response:
        return self._loop.run_until_complete(
            self._client.post(path, content=content, headers=headers),
        )


_APPS: dict[str, _App] = {}


def _app_client(settings: Settings) -> _App:
    key = settings.model_dump_json()
    if key not in _APPS:
        _APPS[key] = _App(settings)
    return _APPS[key]


def _capture_response_headers(resp: httpx.Response) -> tuple[str, dict[str, str]]:
    """Capture every response header the app wrote through its middleware,
    omitting only the per-request headers named in OMITTED_RESPONSE_HEADERS."""
    headers: dict[str, str] = {}
    for raw_name, raw_value in resp.headers.multi_items():
        name = raw_name.lower()
        if name in OMITTED_RESPONSE_HEADERS:
            continue
        assert name not in headers, f"duplicate response header {name}"
        headers[name] = raw_value
    assert headers.get("content-type") == "application/json", headers
    assert int(headers["content-length"]) == len(resp.content), (headers, len(resp.content))
    return resp.content.decode("utf-8"), dict(sorted(headers.items()))


def _request_headers_bytes(boot_headers: list[str], request_id: str) -> list[tuple[bytes, bytes]]:
    raw_headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"x-trustedrouter-internal-token", INTERNAL_TOKEN.encode("ascii")),
        (b"x-request-id", request_id.encode("ascii")),
    ]
    for hdr in boot_headers:
        raw_headers.append((b"x-tr-boot-auth", hdr.encode("latin-1")))
    return raw_headers


def _owner_ask_record(owner_req: dict[str, Any]) -> dict[str, Any]:
    """Unpack the POST /v1/heartbeat fields Python sent to the front door."""
    raw_basis = base64.b64decode(owner_req["Basis"]).decode("utf-8") if "Basis" in owner_req else ""
    return {
        "envelope": owner_req["Envelope"],
        "row": dict(owner_req["Row"]),
        "gateway_seq": int(owner_req["GatewaySeq"]),
        "hash_hex": base64.b64decode(owner_req["Hash"]).hex(),
        "usage": int(owner_req["Usage"]),
        "running": int(owner_req["Running"]),
        "echo_granted": bool(owner_req.get("EchoGranted", False)),
        "basis": raw_basis,
        "counts": {k: int(v) for k, v in owner_req["Counts"].items()},
        "endpoint": owner_req["Endpoint"],
        "tell": bool(owner_req.get("Tell", False)),
    }


def _run_handler_case(
    *,
    name: str,
    catalog_endpoints: list[ModelEndpoint],
    auth: GatewayAuthorization | None,
    req_dict: dict[str, Any],
    boot_mode: str = "valid",
    heartbeat_enabled: bool = True,
    typed_records: bool = True,
    owner_deadline: str = DEADLINE,
    request_id: str | None = None,
) -> dict[str, Any]:
    priv_good, boot_good = _boot_pair(BOOT_SEED, BOOT_KID, verified=True)
    priv_other, boot_other = _boot_pair(OTHER_BOOT_SEED, OTHER_BOOT_KID, verified=True)
    priv_unverified, boot_unverified = _boot_pair(BOOT_SEED, BOOT_KID, verified=False)

    wire_body = json.dumps(req_dict, separators=(",", ":")).encode("utf-8")
    parsed_req = GatewayHeartbeatRequest.model_validate_json(wire_body)

    boots: dict[str, GatewayBoot] = {BOOT_KID: boot_good, OTHER_BOOT_KID: boot_other}
    boot_headers: list[str]
    boot_meta: dict[str, Any]
    if boot_mode == "valid":
        boot_headers = [_boot_header(priv_good, BOOT_KID, wire_body)]
        boot_meta = {"state": "verified", "kid": BOOT_KID}
    elif boot_mode == "absent":
        boot_headers = []
        boot_meta = {"state": "absent", "kid": ""}
    elif boot_mode == "repeated":
        hdr = _boot_header(priv_good, BOOT_KID, wire_body)
        boot_headers = [hdr, hdr]
        boot_meta = {"state": "invalid", "kid": ""}
    elif boot_mode == "malformed":
        boot_headers = ["not-a-boot-header"]
        boot_meta = {"state": "invalid", "kid": ""}
    elif boot_mode == "wrong_kid":
        boot_headers = [_boot_header(priv_other, OTHER_BOOT_KID, wire_body)]
        boot_meta = {"state": "verified", "kid": OTHER_BOOT_KID}
    elif boot_mode == "unknown_boot":
        boots = {}
        boot_headers = [_boot_header(priv_good, BOOT_KID, wire_body)]
        boot_meta = {"state": "invalid", "kid": BOOT_KID}
    elif boot_mode == "unverified_boot":
        boots = {BOOT_KID: boot_unverified}
        boot_headers = [_boot_header(priv_unverified, BOOT_KID, wire_body)]
        boot_meta = {"state": "invalid", "kid": BOOT_KID}
    elif boot_mode == "bad_signature":
        boot_headers = [_boot_header(priv_other, BOOT_KID, wire_body)]
        boot_meta = {"state": "invalid", "kid": BOOT_KID}
    else:
        raise ValueError(f"unknown boot_mode {boot_mode}")

    rows: dict[str, tuple[Any, ...]] = {}
    row_json: dict[str, Any] | None = None
    if auth is not None:
        tup = _db_row_tuple(auth)
        rows[auth.id] = tup
        row_json = _serialize_row(tup)

    req_id = request_id if request_id is not None else ("hb-42" if name == "accept_under_cap_unclamped" else f"hb-{name}"[:64])
    assert 1 <= len(req_id) <= 64 and all(c.isalnum() or c in "-_" for c in req_id), (name, req_id)

    fake_store = _FakeStore(rows, boots, typed_records=typed_records)
    settings = _settings(stage_d_heartbeat_enabled=heartbeat_enabled)
    app_client = _app_client(settings)

    owner_calls: list[dict[str, Any]] = []

    def door_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        owner_calls.append(payload)
        before = 0 if int(payload["GatewaySeq"]) == 1 else 1
        return httpx.Response(
            200,
            json={
                "Status": "accepted",
                "Deadline": owner_deadline,
                "Hold": {"Before": before, "Counts": payload.get("Counts", {}), "Endpoint": payload.get("Endpoint", "")},
            },
        )

    door_client = _SyncFrontDoorClient(
        lambda _b: (DOOR_ADDR,),
        timeout_seconds=FRONT_DOOR_HANG_GUARD_SECONDS,
        clock=_fixed_clock,
        transport=httpx.MockTransport(door_handler),
    )

    canonical_body = json.dumps(
        parsed_req.model_dump(exclude_none=True),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    expected_hash = fh.heartbeat_digest(canonical_body).hex()

    try:
        with (
            _patched_catalog(catalog_endpoints),
            mock.patch.object(gateway, "STORE", fake_store),
            mock.patch.object(gateway, "typed_billing_store", lambda _s: fake_store),
            mock.patch.object(gateway, "_fastpath_front_door", lambda _cfg: door_client),
        ):
            resp = app_client.post(
                "/internal/gateway/heartbeat",
                content=wire_body,
                headers=_request_headers_bytes(boot_headers, req_id),
            )
    finally:
        door_client.close()

    response_body, response_headers = _capture_response_headers(resp)
    assert response_headers.get("x-trustedrouter-request-id") == req_id, (name, response_headers)
    payload = json.loads(response_body)

    if resp.status_code != 200:
        assert isinstance(payload, dict) and "error" in payload, (name, resp.status_code, payload)
        err = payload["error"]
        refusal_by = response_headers.get(gateway.HEARTBEAT_REFUSAL_BY_HEADER.lower(), "")
        if resp.status_code == 503 and err.get("message") == "Stage D heartbeats are disabled":
            reason = "heartbeats_disabled"
        elif resp.status_code == 400 and err.get("message") == "started_at_ms is invalid":
            reason = "bad_started_at"
        elif resp.status_code == 400 and err.get("message") == "usage is too large":
            reason = "bad_usage"
        else:
            reason = str(err.get("reason", ""))
        assert reason != "", (name, resp.status_code, err)
        assert not owner_calls, f"refused case {name} unexpectedly called owner"
        expect: dict[str, Any] = {
            "accepted": False,
            "status": resp.status_code,
            "reason": reason,
            "refusal_by": refusal_by,
            "canonical_hash": expected_hash,
            "response_body": response_body,
            "response_headers": response_headers,
        }
    else:
        assert payload["accepted"] is True
        assert len(owner_calls) == 1, f"accepted case {name} expected 1 owner call, got {len(owner_calls)}"
        owner_req = owner_calls[0]
        running_micro = int(payload["running_micro"])
        cap_micro = int(payload["cap_micro"])
        clamped = min(running_micro, cap_micro)
        assert int(owner_req["Running"]) == clamped, (name, owner_req["Running"], clamped)
        assert owner_req["Hash"] == base64.b64encode(bytes.fromhex(expected_hash)).decode("ascii")
        expect = {
            "accepted": True,
            "status": 200,
            "reason": "",
            "refusal_by": "",
            "canonical_hash": expected_hash,
            "seq": int(payload["seq"]),
            "expires_at_ms": int(payload["expires_at_ms"]),
            "cap_micro": cap_micro,
            "running_micro": running_micro,
            "clamped_running": clamped,
            "response_body": response_body,
            "response_headers": response_headers,
            "owner_ask": _owner_ask_record(owner_req),
        }

    return {
        "name": name,
        "catalog_endpoints": [
            {"id": ep.id, "provider": ep.provider, "model_id": ep.model_id} for ep in catalog_endpoints
        ],
        "heartbeat_enabled": heartbeat_enabled,
        "typed_records": typed_records,
        "row_found": auth is not None,
        "row": row_json,
        "request_headers": {"X-Request-Id": req_id},
        "request_body": wire_body.decode("utf-8"),
        "boot": boot_meta,
        "owner_deadline": owner_deadline,
        "expect": expect,
    }


def _hb_body(
    auth_id: str,
    *,
    endpoint_id: str = OPENAI_ENDPOINT,
    seq: int = 1,
    started_at_ms: int = STARTED_AT_MS,
    elapsed_ms: int = 1000,
    stream: bool = True,
    usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    return {
        "authorization_id": auth_id,
        "seq": seq,
        "started_at_ms": started_at_ms,
        "selected_endpoint_id": endpoint_id,
        "usage": usage if usage is not None else {"input_tokens": 100, "output_tokens": 10},
        "elapsed_ms": elapsed_ms,
        "stream": stream,
    }


def _build_verdict_cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    all_eps = [
        OPENAI_EP, ANTHROPIC_EP, AZURE_CLAUDE_OPUS_EP, AZURE_CLAUDE_SONNET_EP,
        AZURE_CLAUDE_OTHER_EP, AZURE_OPENAI_EP, BEDROCK_CLAUDE_EP, BEDROCK_META_EP,
        VERTEX_CLAUDE_EP, VERTEX_GEMINI_EP, AT_EP,
    ]

    # 1. Kill switch off (refuses 503 before reading row).
    auth = _auth("gwa-v-switch-off", endpoints=[OPENAI_EP])
    cases.append(_run_handler_case(
        name="refuse_heartbeats_disabled",
        catalog_endpoints=[OPENAI_EP],
        auth=auth,
        req_dict=_hb_body(auth.id),
        heartbeat_enabled=False,
    ))

    # 2. Unknown authorization (404).
    cases.append(_run_handler_case(
        name="refuse_unknown_authorization",
        catalog_endpoints=[OPENAI_EP],
        auth=None,
        req_dict=_hb_body("gwa-v-missing"),
    ))

    # 3. Boot header checks (401).
    for mode in ("absent", "repeated", "malformed", "wrong_kid", "unknown_boot", "unverified_boot", "bad_signature"):
        a = _auth(f"gwa-v-boot-{mode}", endpoints=[OPENAI_EP])
        cases.append(_run_handler_case(
            name=f"refuse_boot_{mode}",
            catalog_endpoints=[OPENAI_EP],
            auth=a,
            req_dict=_hb_body(a.id),
            boot_mode=mode,
        ))

    # 4. Typed store off -> 409 out_of_cohort.
    a = _auth("gwa-v-untyped", endpoints=[OPENAI_EP])
    cases.append(_run_handler_case(
        name="refuse_untyped_store",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id),
        typed_records=False,
    ))

    # 5. started_at_ms boundary (accept at max, 400 past max).
    a = _auth("gwa-v-started-max", endpoints=[OPENAI_EP])
    cases.append(_run_handler_case(
        name="accept_started_at_ms_max",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, started_at_ms=MAX_STARTED_AT_MS),
    ))
    a = _auth("gwa-v-started-over", endpoints=[OPENAI_EP])
    cases.append(_run_handler_case(
        name="refuse_started_at_ms_overflow",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, started_at_ms=MAX_STARTED_AT_MS + 1),
    ))

    # 6. counts_fit checks (400 bad_usage, and max int64 sum accepted on free endpoint).
    for label, usage in (
        ("single_output_over_int64", {"input_tokens": 0, "output_tokens": MAX_INT64 + 1}),
        ("four_sum_over_int64", {
            "input_tokens": (1 << 61),
            "output_tokens": (1 << 61),
            "cache_read_input_tokens": (1 << 61),
            "cache_creation_input_tokens": (1 << 61),
        }),
        ("price_tier_over_int64", {"input_tokens": 1, "output_tokens": 1, "price_tier_input_tokens": MAX_INT64 + 1}),
        ("reasoning_over_int64", {"input_tokens": 1, "output_tokens": 1, "reasoning_tokens": MAX_INT64 + 1}),
    ):
        a = _auth(f"gwa-v-fit-{label}", endpoints=[OPENAI_EP])
        cases.append(_run_handler_case(
            name=f"refuse_counts_fit_{label}",
            catalog_endpoints=[OPENAI_EP],
            auth=a,
            req_dict=_hb_body(a.id, usage=usage),
        ))
    a = _auth(
        "gwa-v-fit-max-ok",
        endpoints=[FREE_EP],
        estimated_microdollars=0,
        prompt_tokens=MAX_INT64,
        max_output_tokens=MAX_INT64,
    )
    cases.append(_run_handler_case(
        name="accept_counts_fit_at_int64_max_sum",
        catalog_endpoints=[FREE_EP],
        auth=a,
        req_dict=_hb_body(
            a.id,
            usage={
                "input_tokens": MAX_INT64 - 3,
                "output_tokens": 1,
                "cache_read_input_tokens": 1,
                "cache_creation_input_tokens": 1,
                "price_tier_input_tokens": MAX_INT64,
                "reasoning_tokens": MAX_INT64,
            },
        ),
    ))

    # 7. Settled second-marked row (409 already_terminal, and check ordering before settled).
    a = _auth("gwa-v-settled", endpoints=[OPENAI_EP], settled=True)
    cases.append(_run_handler_case(
        name="refuse_settled_row",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id),
    ))
    cases.append(_run_handler_case(
        name="refuse_settled_row_bad_boot_first",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id),
        boot_mode="absent",
    ))
    cases.append(_run_handler_case(
        name="refuse_settled_row_bad_started_at_first",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, started_at_ms=MAX_STARTED_AT_MS + 1),
    ))
    cases.append(_run_handler_case(
        name="refuse_settled_row_bad_usage_first",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 0, "output_tokens": MAX_INT64 + 1}),
    ))

    # 8. stream=false -> 409 out_of_cohort.
    a = _auth("gwa-v-not-stream", endpoints=[OPENAI_EP])
    cases.append(_run_handler_case(
        name="refuse_stream_false",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, stream=False),
    ))

    # 9. seq wire range (MaxInt64 accepted, MaxInt64+1 -> 409 endpoint_mismatch).
    a = _auth("gwa-v-seq-max", endpoints=[OPENAI_EP])
    cases.append(_run_handler_case(
        name="accept_seq_int64_max",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, seq=MAX_INT64),
    ))
    a = _auth("gwa-v-seq-over", endpoints=[OPENAI_EP])
    cases.append(_run_handler_case(
        name="refuse_seq_over_int64",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, seq=MAX_INT64 + 1),
    ))

    # 10. Token budget rules (under prompt lends headroom, over prompt keeps output budget).
    a = _auth("gwa-v-budget-lend", endpoints=[OPENAI_EP], estimated_microdollars=10_000, prompt_tokens=100, max_output_tokens=50)
    cases.append(_run_handler_case(
        name="accept_token_budget_prompt_lends_to_output",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 40, "output_tokens": 110}),
    ))
    cases.append(_run_handler_case(
        name="refuse_token_budget_prompt_lends_exceeded_by_one",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 40, "output_tokens": 111}),
    ))
    cases.append(_run_handler_case(
        name="accept_token_budget_prompt_overrun_output_at_limit",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 400, "output_tokens": 50}),
    ))
    cases.append(_run_handler_case(
        name="refuse_token_budget_prompt_overrun_output_over_by_one",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 400, "output_tokens": 51}),
    ))
    a = _auth("gwa-v-budget-zero-prompt", endpoints=[OPENAI_EP], estimated_microdollars=10_000, prompt_tokens=0, max_output_tokens=50)
    cases.append(_run_handler_case(
        name="accept_zero_prompt_limit_output_at_limit",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 200, "output_tokens": 50}),
    ))
    cases.append(_run_handler_case(
        name="refuse_zero_prompt_limit_output_over",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 0, "output_tokens": 51}),
    ))

    # 11. A heartbeat's input is the whole prompt, its cached tokens included, for every
    # provider: total_prompt = input, uncached = input - cache_read - cache_creation. So
    # also for Claude (direct, resold and retired), whose own counts leave the cached
    # tokens out: the enclave adds them before it sends. Adding them again here would
    # put each of Claude's at-budget cases over its budget.
    a = _auth("gwa-v-anthropic", endpoints=[ANTHROPIC_EP], estimated_microdollars=10_000, prompt_tokens=100, max_output_tokens=50)
    cases.append(_run_handler_case(
        name="accept_anthropic_cached_input_at_budget",
        catalog_endpoints=all_eps,
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=ANTHROPIC_ENDPOINT, usage={
            "input_tokens": 90, "output_tokens": 60, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="refuse_anthropic_cached_input_over_budget",
        catalog_endpoints=all_eps,
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=ANTHROPIC_ENDPOINT, usage={
            "input_tokens": 90, "output_tokens": 61, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    # Fallback candidate on Bedrock Claude while row primary is OpenAI.
    a = _auth(
        "gwa-v-fallback-bedrock-claude",
        endpoints=[OPENAI_EP, BEDROCK_CLAUDE_EP, BEDROCK_META_EP, VERTEX_CLAUDE_EP, VERTEX_GEMINI_EP, AT_EP],
        estimated_microdollars=10_000,
        prompt_tokens=100,
        max_output_tokens=50,
    )
    cases.append(_run_handler_case(
        name="accept_fallback_bedrock_claude_catalog",
        catalog_endpoints=all_eps,
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=BEDROCK_CLAUDE_ENDPOINT, usage={
            "input_tokens": 90, "output_tokens": 60, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="accept_fallback_bedrock_meta_cached_input",
        catalog_endpoints=all_eps,
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=BEDROCK_META_ENDPOINT, usage={
            "input_tokens": 60, "output_tokens": 90, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="accept_fallback_vertex_claude_retired_id_shape",
        catalog_endpoints=[],  # Retired from catalog: fallback reads provider & model from endpoint id!
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=VERTEX_CLAUDE_ENDPOINT, usage={
            "input_tokens": 90, "output_tokens": 60, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="refuse_fallback_vertex_claude_retired_over_budget",
        catalog_endpoints=[],
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=VERTEX_CLAUDE_ENDPOINT, usage={
            "input_tokens": 90, "output_tokens": 61, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="accept_fallback_vertex_gemini_retired_cached_input",
        catalog_endpoints=[],
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=VERTEX_GEMINI_ENDPOINT, usage={
            "input_tokens": 60, "output_tokens": 90, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="accept_retired_model_containing_at_sign",
        catalog_endpoints=[],
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=AT_ENDPOINT, usage={"input_tokens": 80, "output_tokens": 20}),
    ))
    # Azure Foundry's native Claude 5.6 models and other Azure models.
    a_az = _auth(
        "gwa-v-azure-claude",
        endpoints=[AZURE_CLAUDE_OPUS_EP, AZURE_CLAUDE_SONNET_EP, AZURE_CLAUDE_OTHER_EP, AZURE_OPENAI_EP],
        estimated_microdollars=10_000,
        prompt_tokens=100,
        max_output_tokens=50,
    )
    cases.append(_run_handler_case(
        name="accept_azure_claude_opus_5_6_cached_input_at_budget",
        catalog_endpoints=all_eps,
        auth=a_az,
        req_dict=_hb_body(a_az.id, endpoint_id=AZURE_CLAUDE_OPUS_ENDPOINT, usage={
            "input_tokens": 90, "output_tokens": 60, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="refuse_azure_claude_opus_5_6_cached_input_over_budget",
        catalog_endpoints=all_eps,
        auth=a_az,
        req_dict=_hb_body(a_az.id, endpoint_id=AZURE_CLAUDE_OPUS_ENDPOINT, usage={
            "input_tokens": 90, "output_tokens": 61, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="accept_azure_claude_sonnet_5_6_retired_id_at_budget",
        catalog_endpoints=[],
        auth=a_az,
        req_dict=_hb_body(a_az.id, endpoint_id=AZURE_CLAUDE_SONNET_ENDPOINT, usage={
            "input_tokens": 90, "output_tokens": 60, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="refuse_azure_claude_sonnet_5_6_retired_id_over_budget",
        catalog_endpoints=[],
        auth=a_az,
        req_dict=_hb_body(a_az.id, endpoint_id=AZURE_CLAUDE_SONNET_ENDPOINT, usage={
            "input_tokens": 90, "output_tokens": 61, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="accept_azure_non_5_6_claude_cached_input",
        catalog_endpoints=all_eps,
        auth=a_az,
        req_dict=_hb_body(a_az.id, endpoint_id=AZURE_CLAUDE_OTHER_ENDPOINT, usage={
            "input_tokens": 60, "output_tokens": 90, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    cases.append(_run_handler_case(
        name="accept_azure_openai_cached_input",
        catalog_endpoints=all_eps,
        auth=a_az,
        req_dict=_hb_body(a_az.id, endpoint_id=AZURE_OPENAI_ENDPOINT, usage={
            "input_tokens": 60, "output_tokens": 90, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10,
        }),
    ))
    # Where cached + created > input_tokens: uncached clamps to 0 (no error).
    cases.append(_run_handler_case(
        name="accept_cached_exceeds_input_clamps_uncached",
        catalog_endpoints=all_eps,
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=OPENAI_ENDPOINT, usage={
            "input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 15,
        }),
    ))
    # Unknown endpoint not in pricing_snapshot -> 409 endpoint_mismatch.
    cases.append(_run_handler_case(
        name="refuse_endpoint_not_in_pricing_snapshot",
        catalog_endpoints=all_eps,
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id="missing/model@openai/prepaid"),
    ))

    # 12. Pricing details: half-up rounding, min 1 microdollar, zero charge, request fee, tiers, Fugu tier basis.
    a = _auth("gwa-v-half-up", endpoints=[HALF_UP_EP], estimated_microdollars=100, prompt_tokens=1_000_000, max_output_tokens=1_000_000)
    cases.append(_run_handler_case(
        name="accept_rounding_half_up_below_half_floor_to_one",
        catalog_endpoints=[HALF_UP_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 499_999, "output_tokens": 0}),
    ))
    cases.append(_run_handler_case(
        name="accept_rounding_half_up_exact_half",
        catalog_endpoints=[HALF_UP_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 1_500_000, "output_tokens": 499_999}),
    ))
    a = _auth("gwa-v-free", endpoints=[FREE_EP], estimated_microdollars=0, prompt_tokens=100, max_output_tokens=50)
    cases.append(_run_handler_case(
        name="accept_zero_charge_on_free_endpoint",
        catalog_endpoints=[FREE_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 100, "output_tokens": 50}),
    ))
    a = _auth("gwa-v-req-fee", endpoints=[REQ_FEE_EP], estimated_microdollars=500, prompt_tokens=100, max_output_tokens=50)
    cases.append(_run_handler_case(
        name="accept_request_fee_with_zero_tokens",
        catalog_endpoints=[REQ_FEE_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 0, "output_tokens": 0}),
    ))
    # Tiered pricing: non-Fugu ignores price_tier_input_tokens; Fugu honors it!
    a = _auth("gwa-v-tiered-openai", endpoints=[TIERED_OPENAI_EP], estimated_microdollars=10_000, prompt_tokens=500, max_output_tokens=100)
    cases.append(_run_handler_case(
        name="accept_tiered_at_boundary_100",
        catalog_endpoints=[TIERED_OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 100, "output_tokens": 10}),
    ))
    cases.append(_run_handler_case(
        name="accept_tiered_above_boundary_101_ignores_price_tier_basis",
        catalog_endpoints=[TIERED_OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 101, "output_tokens": 10, "price_tier_input_tokens": 50}),
    ))
    # Claude's cached tokens are in its input once: a prompt at the boundary stays in its tier.
    a = _auth("gwa-v-tiered-claude", endpoints=[TIERED_CLAUDE_EP], estimated_microdollars=10_000, prompt_tokens=500, max_output_tokens=100)
    for name, prompt in (("accept_tiered_claude_cached_input_at_boundary_100", 100),
                         ("accept_tiered_claude_cached_input_above_boundary_101", 101)):
        cases.append(_run_handler_case(
            name=name,
            catalog_endpoints=[TIERED_CLAUDE_EP],
            auth=a,
            req_dict=_hb_body(a.id, endpoint_id=ANTHROPIC_ENDPOINT, usage={
                "input_tokens": prompt, "output_tokens": 10, "cache_read_input_tokens": 60, "cache_creation_input_tokens": 20,
            }),
        ))
    # Cached counts above the input: the uncached part is 0, not less, so the tier is that of the
    # 110 cached tokens. A negative one would leave 50 and the lower tier.
    cases.append(_run_handler_case(
        name="accept_tiered_cached_exceeds_input_clamps_uncached",
        catalog_endpoints=[TIERED_CLAUDE_EP],
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=ANTHROPIC_ENDPOINT, usage={
            "input_tokens": 50, "output_tokens": 10, "cache_read_input_tokens": 80, "cache_creation_input_tokens": 30,
        }),
    ))
    a = _auth("gwa-v-fugu", endpoints=[FUGU_EP], estimated_microdollars=10_000, prompt_tokens=500, max_output_tokens=100)
    cases.append(_run_handler_case(
        name="accept_fugu_honors_price_tier_basis_in_catalog",
        catalog_endpoints=[FUGU_EP],
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=FUGU_ENDPOINT, usage={
            "input_tokens": 101, "output_tokens": 10, "price_tier_input_tokens": 50,
        }),
    ))
    cases.append(_run_handler_case(
        name="accept_fugu_honors_price_tier_basis_retired_id_fallback",
        catalog_endpoints=[],
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=FUGU_ENDPOINT, usage={
            "input_tokens": 101, "output_tokens": 10, "price_tier_input_tokens": 50,
        }),
    ))
    cases.append(_run_handler_case(
        name="accept_fugu_ignores_price_tier_basis_above_total_prompt",
        catalog_endpoints=[FUGU_EP],
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=FUGU_ENDPOINT, usage={
            "input_tokens": 101, "output_tokens": 10, "price_tier_input_tokens": 200,
        }),
    ))
    # Fugu as a fallback of another provider's row, retired from the catalog: only the endpoint's
    # own id says that it is Fugu, whose tier count is read. By the row's provider it would be 484.
    a = _auth(
        "gwa-v-fallback-fugu", endpoints=[OPENAI_EP, FUGU_EP], estimated_microdollars=10_000, prompt_tokens=500,
        max_output_tokens=100,
    )
    cases.append(_run_handler_case(
        name="accept_fallback_fugu_retired_honors_price_tier_basis",
        catalog_endpoints=[],
        auth=a,
        req_dict=_hb_body(a.id, endpoint_id=FUGU_ENDPOINT, usage={
            "input_tokens": 101, "output_tokens": 10, "price_tier_input_tokens": 50,
        }),
    ))

    # 13. Prompt overrun allowance and clamped running total!
    # prompt_limit=100 (@ 1/tok = 100), cap=200 (allows 50 output @ 2/tok = 100).
    # Prompt 400 (@ 1/tok = 400) -> prompt_overrun = 400 - 100 = 300 -> ceiling = 200 + 300 = 500!
    a = _auth("gwa-v-overrun", endpoints=[OPENAI_EP], estimated_microdollars=200, prompt_tokens=100, max_output_tokens=100)
    cases.append(_run_handler_case(
        name="accept_under_cap_unclamped",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 100, "output_tokens": 25}),  # running=150 <= cap=200
    ))
    cases.append(_run_handler_case(
        name="accept_prompt_overrun_clamped_to_cap",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 400, "output_tokens": 50}),  # running=500 == ceiling=500, clamped=200
    ))
    cases.append(_run_handler_case(
        name="refuse_prompt_overrun_exceeds_ceiling_by_one_output",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 400, "output_tokens": 51}),  # running=502 > ceiling=500
    ))
    cases.append(_run_handler_case(
        name="refuse_charge_over_cap_without_prompt_overrun",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 50, "output_tokens": 76}),  # running=202 > cap=200 (overrun=0)
    ))
    # Actual input/output override input/output in pricing and budget!
    cases.append(_run_handler_case(
        name="accept_actual_tokens_override_in_pricing",
        catalog_endpoints=[OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={
            "actual_input_tokens": 100, "actual_output_tokens": 20, "input_tokens": 999, "output_tokens": 999,
        }),
    ))
    # Prompt overrun with tiered pricing crossing tier boundary.
    a = _auth("gwa-v-tiered-overrun", endpoints=[TIERED_OPENAI_EP], estimated_microdollars=300, prompt_tokens=100, max_output_tokens=50)
    cases.append(_run_handler_case(
        name="accept_tiered_prompt_overrun_clamped",
        catalog_endpoints=[TIERED_OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 150, "output_tokens": 25}),
    ))
    cases.append(_run_handler_case(
        name="refuse_tiered_prompt_overrun_exceeds_ceiling",
        catalog_endpoints=[TIERED_OPENAI_EP],
        auth=a,
        req_dict=_hb_body(a.id, usage={"input_tokens": 150, "output_tokens": 26}),
    ))
    # Owner deadline above the half-millisecond boundary must floor, not round.
    a_floor = _auth("gwa-v-deadline-floor", endpoints=[OPENAI_EP], estimated_microdollars=1_000, prompt_tokens=100, max_output_tokens=100)
    cases.append(_run_handler_case(
        name="accept_deadline_above_half_millisecond",
        catalog_endpoints=[OPENAI_EP],
        auth=a_floor,
        req_dict=_hb_body(a_floor.id, usage={"input_tokens": 100, "output_tokens": 25}),
        owner_deadline=DEADLINE_ABOVE_HALF_MS,
    ))
    return cases


def _build_pure_cases() -> list[dict[str, Any]]:
    """Direct evaluate_heartbeat_pure cases for legacy cohorts, fee layers,
    missing limits/snapshots, and non-standard endpoint ids."""
    cases: list[dict[str, Any]] = []
    legacy_cand: dict[str, Any] = {
        "endpoint_id": "anthropic/test",
        "price_history_version": 1,
        "rates": {
            "input_micro_per_million": 1_000_000,
            "output_micro_per_million": 2_000_000,
            "cached_input_micro_per_million": 500_000,
            "cache_creation_micro_per_million": 1_250_000,
        },
        "tiers": [
            {
                "max_prompt_tokens": 100,
                "rates": {
                    "input_micro_per_million": 1_000_000,
                    "output_micro_per_million": 2_000_000,
                    "cached_input_micro_per_million": 500_000,
                    "cache_creation_micro_per_million": 1_250_000,
                },
            },
            {
                "max_prompt_tokens": None,
                "rates": {
                    "input_micro_per_million": 3_000_000,
                    "output_micro_per_million": 6_000_000,
                    "cached_input_micro_per_million": 1_500_000,
                    "cache_creation_micro_per_million": 3_750_000,
                },
            },
        ],
        "request_fee_micro": 10,
        "rounding": "half_up_per_million",
    }
    legacy_doc: dict[str, Any] = {
        "v": 1,
        "kind": "endpoint",
        "candidates": [legacy_cand],
    }
    legacy_snap = canonical_pricing_snapshot(legacy_doc)
    bad_round_snap = canonical_pricing_snapshot({
        **legacy_doc,
        "candidates": [{**legacy_cand, "rounding": "other_rounding"}],
    })

    def add_pure(
        name: str,
        *,
        provider: str = "anthropic",
        model_id: str = "anthropic/claude-made-up",
        estimated_microdollars: int = 500,
        settled: bool = False,
        pricing_snapshot: str | None = legacy_snap,
        stage_d_reason: str = "ok",
        prompt_tokens: int | None = 100,
        max_output_tokens: int | None = 100,
        receipt_fee_bps: int = 0,
        app_markup_bps: int = 0,
        endpoint_id: str = "anthropic/test",
        candidate_endpoints: list[str] | None = None,
        catalog_endpoints: list[ModelEndpoint] | None = None,
        seq: int = 1,
        stream: bool = True,
        usage: dict[str, int] | None = None,
    ) -> None:
        full_usage = {
            "input_tokens": 100,
            "output_tokens": 10,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "price_tier_input_tokens": 0,
            "reasoning_tokens": 0,
            **(usage or {}),
        }
        cand_eps = candidate_endpoints if candidate_endpoints is not None else [endpoint_id]
        cat_eps = catalog_endpoints or []
        auth = GatewayAuthorization(
            id=f"gwa-pure-{name}",
            workspace_id=WORKSPACE_ID,
            key_hash=KEY_HASH,
            model_id=model_id,
            provider=provider,
            usage_type=UsageType.CREDITS,
            estimated_microdollars=estimated_microdollars,
            credit_reservation_id=f"res-pure-{name}",
            settled=settled,
            created_at=CREATED_AT,
            endpoint_id=cand_eps[0] if cand_eps else None,
            candidate_endpoint_ids=cand_eps,
            candidate_model_ids=[model_id for _ in cand_eps],
            stage_d_reason=stage_d_reason,
            stage_d_prompt_tokens=prompt_tokens,
            stage_d_max_output_tokens=max_output_tokens,
            pricing_snapshot=pricing_snapshot,
            receipt_fee_basis_points=receipt_fee_bps,
            app_markup_basis_points=app_markup_bps,
        )
        with _patched_catalog(cat_eps):
            res = evaluate_heartbeat_pure(
                auth,
                seq=seq,
                selected_endpoint_id=endpoint_id,
                usage=full_usage,
                stream=stream,
            )
        expect: dict[str, Any] = {
            "accepted": res.accepted,
            "reason": res.reason or "",
        }
        if res.accepted:
            assert res.cap_micro is not None and res.running_micro is not None
            expect["cap_micro"] = int(res.cap_micro)
            expect["running_micro"] = int(res.running_micro)
            expect["clamped_running"] = min(int(res.running_micro), int(res.cap_micro))
        cases.append({
            "name": name,
            "catalog_endpoints": [
                {"id": ep.id, "provider": ep.provider, "model_id": ep.model_id} for ep in cat_eps
            ],
            "row": {
                "provider": provider,
                "model_id": model_id,
                "estimated_microdollars": estimated_microdollars,
                "settled": settled,
                "pricing_snapshot": pricing_snapshot,
                "stage_d_reason": stage_d_reason,
                "stage_d_prompt_tokens": prompt_tokens,
                "stage_d_max_output_tokens": max_output_tokens,
                "receipt_fee_basis_points": receipt_fee_bps,
                "app_markup_basis_points": app_markup_bps,
                "endpoint_id": cand_eps[0] if cand_eps else "",
                "candidate_endpoint_ids": cand_eps,
                "candidate_model_ids": [model_id for _ in cand_eps],
            },
            "seq": seq,
            "selected_endpoint_id": endpoint_id,
            "stream": stream,
            "usage": full_usage,
            "expect": expect,
        })

    # Whose endpoint it is matters for one thing alone: only Fugu's own tier count is
    # read in a billing snapshot. The catalog says so before the endpoint's id does, and
    # the row where neither can.
    for name, endpoint_id, provider, model_id, listed in (
        ("catalog_precedes_id_shape_private_price_tier", "alias/model@amazon-bedrock/prepaid",
         OPENAI_PROVIDER, OPENAI_MODEL, True),
        ("row_identity_without_id_shape_private_price_tier", "fugu/test", FUGU_PROVIDER, FUGU_MODEL, False),
    ):
        fugu_ep = replace(FUGU_EP, id=endpoint_id)
        add_pure(
            name,
            provider=provider,
            model_id=model_id,
            pricing_snapshot=canonical_pricing_snapshot(endpoint_pricing_document((fugu_ep,))),
            endpoint_id=endpoint_id,
            catalog_endpoints=[fugu_ep] if listed else [],
            prompt_tokens=500,
            estimated_microdollars=10_000,
            usage={"input_tokens": 101, "output_tokens": 10, "price_tier_input_tokens": 50},
        )
    add_pure("legacy_claude_cached_input", usage={"input_tokens": 80, "output_tokens": 10, "cache_read_input_tokens": 20})
    add_pure("legacy_receipt_and_app_fees", receipt_fee_bps=1200, app_markup_bps=1250, estimated_microdollars=500)
    add_pure("legacy_receipt_and_app_fees_prompt_overrun", receipt_fee_bps=1200, app_markup_bps=1250, estimated_microdollars=200, usage={"input_tokens": 200, "output_tokens": 10})
    add_pure("legacy_non_billing_snapshot_honors_price_tier_basis", app_markup_bps=100, estimated_microdollars=1000, usage={"input_tokens": 120, "output_tokens": 10, "price_tier_input_tokens": 50})
    add_pure("missing_pricing_snapshot", pricing_snapshot=None)
    add_pure("missing_prompt_limit", prompt_tokens=None)
    add_pure("missing_output_limit", max_output_tokens=None)
    add_pure("unsupported_rounding", pricing_snapshot=bad_round_snap)
    add_pure("invalid_receipt_fee_below_standard", receipt_fee_bps=100)
    add_pure(
        "legacy_receipt_fee_max_int64",
        receipt_fee_bps=MAX_INT64,
        estimated_microdollars=MAX_INT64,
        usage={"input_tokens": 100, "output_tokens": 10},
    )
    # Speech snapshot model exceptions (stage_d.SPEECH_SNAPSHOT_MODELS): valid
    # models qualify for billing_pricing_snapshot and strip price_tier_input_tokens;
    # unlisted models do not qualify and keep the legacy price_tier_input_tokens.
    for case_name, model_id in (
        ("speech_snapshot_gemini_2_5_flash_tts_strips_price_tier_basis", "google/gemini-2.5-flash-tts"),
        ("speech_snapshot_gemini_2_5_pro_tts_strips_price_tier_basis", "google/gemini-2.5-pro-tts"),
        ("speech_snapshot_gemini_3_1_flash_tts_preview_strips_price_tier_basis", "google/gemini-3.1-flash-tts-preview"),
        ("speech_snapshot_unlisted_preview_tts_keeps_price_tier_basis", "google/gemini-2.5-flash-preview-tts"),
    ):
        ep_id = f"{model_id}@google-ai-studio/prepaid"
        snap = canonical_pricing_snapshot({
            **legacy_doc,
            "candidates": [{**legacy_cand, "endpoint_id": ep_id}],
        })
        add_pure(
            case_name,
            provider="google-ai-studio",
            model_id=model_id,
            pricing_snapshot=snap,
            stage_d_reason="speech_token_usage",
            endpoint_id=ep_id,
            estimated_microdollars=10_000,
            prompt_tokens=200,
            max_output_tokens=100,
            usage={"input_tokens": 120, "output_tokens": 10, "price_tier_input_tokens": 50},
        )
    add_pure(
        "leased_not_streaming_refused",
        pricing_snapshot=legacy_snap,
        stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON,
        stream=True,
    )
    add_pure(
        "leased_messages_refused",
        pricing_snapshot=legacy_snap,
        stage_d_reason=MESSAGES_SNAPSHOT_REASON,
        stream=True,
    )
    return cases


def _build_row_cases() -> list[dict[str, Any]]:
    """Rows verified through Python's real read_gateway_authorization so Go's
    edgeheartbeat.ParseRow holds the exact same open and settled invariants."""
    cases: list[dict[str, Any]] = []

    def check_case(name: str, row_tuple: tuple[Any, ...], expect_status: str) -> None:
        reader = _RowReader({str(row_tuple[0]): row_tuple})
        with _patched_catalog([OPENAI_EP]):
            if expect_status == "unreadable":
                try:
                    read_gateway_authorization(reader, param_types, str(row_tuple[0]))
                except AuthorizationDataError:
                    pass
                else:
                    raise AssertionError(f"expected Python read_gateway_authorization to reject {name}")
            else:
                got = read_gateway_authorization(reader, param_types, str(row_tuple[0]))
                assert got is not None, name
                if expect_status == "ok":
                    assert got.lease_mark == "settle,hb", name
                elif expect_status == "not_marked":
                    assert got.lease_mark != "settle,hb", name
        cases.append({
            "name": name,
            "row": _serialize_row(row_tuple),
            "expect_status": expect_status,
        })

    open_auth = _auth("gwa-row-open", endpoints=[OPENAI_EP])
    check_case("open_valid", _db_row_tuple(open_auth), "ok")

    settle_only = _auth("gwa-row-settle-only", endpoints=[OPENAI_EP], lease_mark="settle")
    check_case("open_not_marked_settle_only", _db_row_tuple(settle_only), "not_marked")

    unmarked = _auth("gwa-row-unmarked", endpoints=[OPENAI_EP], lease_mark=None, lease_id=None)
    check_case("open_not_marked_unmarked", _db_row_tuple(unmarked), "not_marked")

    settled_base = _auth("gwa-row-settled", endpoints=[OPENAI_EP], settled=True)
    base_payload = json.loads(_authorization_payload_json(settled_base))
    check_case("settled_valid_no_heartbeats", _db_row_tuple(settled_base), "ok")

    hb_started = "2026-10-14T12:00:01Z"
    hb_at = "2026-10-14T12:00:05.500000Z"
    hb_hash = "ab" * 32
    hb_usage = json.dumps(
        {
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "input_tokens": 80,
            "output_tokens": 15,
            "price_tier_input_tokens": 0,
            "reasoning_tokens": 0,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    settled_with_hb = _auth(
        "gwa-row-settled-hb",
        endpoints=[OPENAI_EP],
        settled=True,
        heartbeat_seq=2,
        started_at=hb_started,
        heartbeat_at=hb_at,
        heartbeat_hash=hb_hash,
        selected_endpoint_id=OPENAI_ENDPOINT,
        delivered_usage=hb_usage,
    )
    hb_payload = json.loads(_authorization_payload_json(settled_with_hb))
    check_case("settled_valid_with_heartbeats", _db_row_tuple(settled_with_hb), "ok")

    def mutate_settled(
        name: str,
        auth_obj: GatewayAuthorization,
        base_obj: dict[str, Any],
        *,
        set_fields: dict[str, Any] | None = None,
        drop_fields: tuple[str, ...] = (),
        typed_overrides: dict[str, Any] | None = None,
    ) -> None:
        doc = dict(base_obj)
        for k in drop_fields:
            doc.pop(k, None)
        if set_fields:
            doc.update(set_fields)
        raw = json.dumps(doc, sort_keys=True, separators=(",", ":"))
        check_case(
            name,
            _db_row_tuple(auth_obj, payload_override=raw, typed_overrides=typed_overrides),
            "unreadable",
        )

    # Finding 2: settled payload heartbeat facts must match typed columns by value.
    mutate_settled("settled_unreadable_payload_heartbeat_seq_differs", settled_base, base_payload, set_fields={"heartbeat_seq": 1})
    mutate_settled("settled_unreadable_typed_heartbeat_seq_differs", settled_with_hb, hb_payload, set_fields={"heartbeat_seq": 1})
    mutate_settled("settled_unreadable_heartbeat_hash_differs", settled_with_hb, hb_payload, set_fields={"heartbeat_hash": "cd" * 32})
    mutate_settled("settled_unreadable_started_at_differs", settled_with_hb, hb_payload, set_fields={"started_at": "2026-10-14T12:00:02Z"})
    mutate_settled("settled_unreadable_heartbeat_at_differs", settled_with_hb, hb_payload, set_fields={"heartbeat_at": "2026-10-14T12:00:06Z"})
    mutate_settled("settled_unreadable_selected_endpoint_differs", settled_with_hb, hb_payload, set_fields={"selected_endpoint_id": "other/ep@openai/prepaid"})
    mutate_settled("settled_unreadable_delivered_usage_differs", settled_with_hb, hb_payload, set_fields={"delivered_usage": "{}"})
    mutate_settled("settled_unreadable_extra_heartbeat_fields_when_seq_zero", settled_base, base_payload, set_fields={"heartbeat_hash": hb_hash})
    mutate_settled("settled_unreadable_missing_heartbeat_seq", settled_base, base_payload, drop_fields=("heartbeat_seq",))

    # Finding 3: settled payload rejects missing, null, and unknown members.
    mutate_settled("settled_unreadable_app_id_null", settled_base, base_payload, set_fields={"app_id": None})
    mutate_settled("settled_unreadable_missing_app_id", settled_base, base_payload, drop_fields=("app_id",))
    mutate_settled("settled_unreadable_missing_app_markup_bps", settled_base, base_payload, drop_fields=("app_markup_basis_points",))
    mutate_settled("settled_unreadable_missing_receipt_fee_bps", settled_base, base_payload, drop_fields=("receipt_fee_basis_points",))
    mutate_settled("settled_unreadable_missing_custom_markup_bps", settled_base, base_payload, drop_fields=("custom_model_markup_basis_points",))
    mutate_settled("settled_unreadable_missing_additional_cost", settled_base, base_payload, drop_fields=("additional_cost_reservation_microdollars",))
    mutate_settled("settled_unreadable_missing_native_batch", settled_base, base_payload, drop_fields=("native_batch_eligible",))
    mutate_settled("settled_unreadable_extra_finalized_request_id", settled_base, base_payload, set_fields={"finalized_request_id": "req-made-up"})
    mutate_settled("settled_unreadable_null_region", settled_base, base_payload, set_fields={"region": None})
    mutate_settled("settled_unreadable_null_started_at", settled_base, base_payload, set_fields={"started_at": None})
    mutate_settled("settled_unreadable_extra_unknown_field", settled_base, base_payload, set_fields={"unknown_member": 1})

    refunded_base = _auth(
        "gwa-row-refunded",
        endpoints=[OPENAI_EP],
        settled=True,
        finalization_outcome="refunded",
        finalized_cost_microdollars=0,
        finalized_generation_id=None,
        finalized_input_tokens=0,
        finalized_output_tokens=0,
        finalized_reasoning_tokens=0,
        finalized_cached_input_tokens=0,
    )
    refunded_payload = json.loads(_authorization_payload_json(refunded_base))
    mutate_settled("settled_unreadable_null_finalized_generation_id", refunded_base, refunded_payload, set_fields={"finalized_generation_id": None})

    # Settled payload idempotency fields follow Python's reader
    # (storage_gcp_request_records.py): either or both fields may be absent when
    # the typed fingerprint matches NULL, and any string fingerprint matching the
    # typed column is accepted, whereas explicit null or typed mismatch is rejected.
    no_idem_doc = dict(base_payload)
    no_idem_doc.pop("idempotency_key", None)
    no_idem_raw = json.dumps(no_idem_doc, sort_keys=True, separators=(",", ":"))
    check_case(
        "settled_valid_without_idempotency_key",
        _db_row_tuple(settled_base, payload_override=no_idem_raw),
        "ok",
    )
    no_both_idem_doc = dict(no_idem_doc)
    no_both_idem_doc.pop("idempotency_fingerprint", None)
    no_both_idem_raw = json.dumps(no_both_idem_doc, sort_keys=True, separators=(",", ":"))
    check_case(
        "settled_valid_without_idempotency_fields",
        _db_row_tuple(
            settled_base,
            payload_override=no_both_idem_raw,
            typed_overrides={"idempotency_fingerprint": None},
        ),
        "ok",
    )
    no_fp_doc = dict(base_payload)
    no_fp_doc.pop("idempotency_fingerprint", None)
    no_fp_raw = json.dumps(no_fp_doc, sort_keys=True, separators=(",", ":"))
    check_case(
        "settled_valid_without_idempotency_fingerprint",
        _db_row_tuple(
            settled_base,
            payload_override=no_fp_raw,
            typed_overrides={"idempotency_fingerprint": None},
        ),
        "ok",
    )
    non_hex_fp_doc = dict(base_payload, idempotency_fingerprint="fp-made-up")
    non_hex_fp_raw = json.dumps(non_hex_fp_doc, sort_keys=True, separators=(",", ":"))
    check_case(
        "settled_valid_non_hex_idempotency_fingerprint",
        _db_row_tuple(
            settled_base,
            payload_override=non_hex_fp_raw,
            typed_overrides={"idempotency_fingerprint": "fp-made-up"},
        ),
        "ok",
    )
    mutate_settled("settled_unreadable_null_idempotency_key", settled_base, base_payload, set_fields={"idempotency_key": None})
    mutate_settled(
        "settled_unreadable_null_idempotency_fingerprint",
        settled_base,
        base_payload,
        set_fields={"idempotency_fingerprint": None},
        typed_overrides={"idempotency_fingerprint": None},
    )
    mutate_settled(
        "settled_unreadable_missing_payload_idempotency_fingerprint",
        settled_base,
        base_payload,
        drop_fields=("idempotency_fingerprint",),
    )
    mutate_settled(
        "settled_unreadable_extra_payload_idempotency_fingerprint",
        settled_base,
        base_payload,
        typed_overrides={"idempotency_fingerprint": None},
    )

    ns_open_settle = _auth(
        "gwa-row-ns-settle",
        endpoints=[OPENAI_EP],
        stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON,
        lease_mark="settle",
    )
    check_case("open_not_marked_leased_not_streaming", _db_row_tuple(ns_open_settle), "not_marked")

    ns_open_hb = _auth(
        "gwa-row-ns-hb",
        endpoints=[OPENAI_EP],
        stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON,
        lease_mark="settle,hb",
    )
    check_case("open_unreadable_leased_not_streaming_second_mark", _db_row_tuple(ns_open_hb), "unreadable")

    mutate_settled(
        "settled_unreadable_leased_not_streaming_second_mark",
        settled_base,
        base_payload,
        set_fields={"stage_d_reason": NOT_STREAMING_SNAPSHOT_REASON},
    )

    msg_open_settle = _auth(
        "gwa-row-msg-settle",
        endpoints=[OPENAI_EP],
        stage_d_reason=MESSAGES_SNAPSHOT_REASON,
        lease_mark="settle",
    )
    check_case("open_not_marked_leased_messages", _db_row_tuple(msg_open_settle), "not_marked")

    msg_open_hb = _auth(
        "gwa-row-msg-hb",
        endpoints=[OPENAI_EP],
        stage_d_reason=MESSAGES_SNAPSHOT_REASON,
        lease_mark="settle,hb",
    )
    check_case("open_unreadable_leased_messages_second_mark", _db_row_tuple(msg_open_hb), "unreadable")

    mutate_settled(
        "settled_unreadable_leased_messages_second_mark",
        settled_base,
        base_payload,
        set_fields={"stage_d_reason": MESSAGES_SNAPSHOT_REASON},
    )

    return cases


def _build_pass_cases() -> list[dict[str, Any]]:
    """Pre-owner pass causes covering every edgeheartbeat.PassCause value."""
    cases: list[dict[str, Any]] = []
    open_auth = _auth("gwa-pass-open", endpoints=[OPENAI_EP])
    open_row = _serialize_row(_db_row_tuple(open_auth))
    req_body = json.dumps(_hb_body(open_auth.id), separators=(",", ":"))
    cases.append({
        "name": "pass_boot_unread_matching_kid",
        "catalog_endpoints": [{"id": OPENAI_EP.id, "provider": OPENAI_EP.provider, "model_id": OPENAI_EP.model_id}],
        "heartbeat_enabled": True,
        "typed_records": True,
        "row_found": True,
        "row": open_row,
        "unleased": False,
        "request_body": req_body,
        "boot": {"state": "unread", "kid": BOOT_KID},
        "expect_pass": "boot_unread",
    })
    cases.append({
        "name": "pass_boot_unchecked",
        "catalog_endpoints": [{"id": OPENAI_EP.id, "provider": OPENAI_EP.provider, "model_id": OPENAI_EP.model_id}],
        "heartbeat_enabled": True,
        "typed_records": True,
        "row_found": True,
        "row": open_row,
        "unleased": False,
        "request_body": req_body,
        "boot": {"state": "unchecked", "kid": ""},
        "expect_pass": "boot_unchecked",
    })

    # Unleased row with usage exceeding int64: Python skips leased counts_fit
    # and routes to heartbeat_gateway_typed; Go passes as usage_overflow.
    unleased_auth = _auth(
        "gwa-pass-unleased",
        endpoints=[OPENAI_EP],
        fastpath_envelope=None,
        fastpath_end_of_life=None,
        lease_mark=None,
        lease_id=None,
    )
    overflow_req_dict = _hb_body(unleased_auth.id, usage={"input_tokens": 0, "output_tokens": MAX_INT64 + 1})
    overflow_wire = json.dumps(overflow_req_dict, separators=(",", ":")).encode("utf-8")
    parsed_overflow = GatewayHeartbeatRequest.model_validate_json(overflow_wire)
    priv_good, boot_good = _boot_pair(BOOT_SEED, BOOT_KID, verified=True)
    reached_typed = False

    class _UnleasedStore(_FakeStore):
        def heartbeat_gateway_typed(self, **_kwargs: Any) -> Any:
            nonlocal reached_typed
            reached_typed = True
            raise HTTPException(status_code=500, detail="reached_typed")

    tup = _db_row_tuple(unleased_auth)
    fake_store = _UnleasedStore({unleased_auth.id: tup}, {BOOT_KID: boot_good}, typed_records=True)
    starlette_req = _starlette_request(overflow_wire, [_boot_header(priv_good, BOOT_KID, overflow_wire)])
    with (
        _patched_catalog([OPENAI_EP]),
        mock.patch.object(gateway, "STORE", fake_store),
        mock.patch.object(gateway, "typed_billing_store", lambda _s: fake_store),
    ):
        try:
            asyncio.run(gateway.heartbeat_gateway(starlette_req, parsed_overflow, _settings()))
        except HTTPException as exc:
            assert exc.detail == "reached_typed"
    assert reached_typed, "expected unleased overflow heartbeat to bypass leased bad_usage"

    cases.append({
        "name": "pass_usage_overflow_unleased",
        "catalog_endpoints": [{"id": OPENAI_EP.id, "provider": OPENAI_EP.provider, "model_id": OPENAI_EP.model_id}],
        "heartbeat_enabled": True,
        "typed_records": True,
        "row_found": True,
        "row": _serialize_row(tup),
        "unleased": True,
        "request_body": overflow_wire.decode("utf-8"),
        "boot": {"state": "verified", "kid": BOOT_KID},
        "expect_pass": "usage_overflow",
    })
    return cases


class _StatefulOwner:
    """In-memory mock lease owner enforcing the shared heartbeat rules across a
    whole stream (owner/requests.go:HeartbeatWith)."""

    def __init__(self) -> None:
        self.held_seq: int = 0
        self.held_hash: str = ""
        self.held_endpoint: str = ""
        self.held_counts: dict[str, int] | None = None
        self.held_deadline: str = ""
        self.next_deadline: str = DEADLINE
        self.calls: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.calls.append(payload)
        seq = int(payload["GatewaySeq"])
        req_hash = str(payload["Hash"])
        endpoint = str(payload.get("Endpoint") or "")
        counts = dict(payload.get("Counts") or {})
        before = self.held_seq

        if self.held_seq > 0:
            if seq < self.held_seq or (seq == self.held_seq and req_hash != self.held_hash):
                return httpx.Response(200, json={"Status": "stale", "Hold": {"Before": before, "Rule": "stale_seq"}})
            if seq == self.held_seq:
                return httpx.Response(
                    200,
                    json={
                        "Status": "accepted",
                        "Deadline": self.held_deadline,
                        "Hold": {"Before": before, "Counts": self.held_counts or {}, "Endpoint": self.held_endpoint},
                    },
                )
        if (self.held_seq == 0 and seq != 1) or (self.held_seq > 0 and endpoint != self.held_endpoint):
            return httpx.Response(200, json={"Status": "rejected", "Hold": {"Before": before, "Rule": "endpoint_mismatch"}})
        if self.held_counts is not None and any(int(counts.get(k, 0)) < int(self.held_counts.get(k, 0)) for k in counts):
            return httpx.Response(200, json={"Status": "rejected", "Hold": {"Before": before, "Rule": "usage_regression"}})

        self.held_seq = seq
        self.held_hash = req_hash
        self.held_endpoint = endpoint
        self.held_counts = counts
        self.held_deadline = self.next_deadline
        return httpx.Response(
            200,
            json={
                "Status": "accepted",
                "Deadline": self.held_deadline,
                "Hold": {"Before": before, "Counts": counts, "Endpoint": endpoint},
            },
        )


def _run_stream_case(
    *,
    name: str,
    catalog_endpoints: list[ModelEndpoint],
    auth: GatewayAuthorization,
    step_specs: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    priv_good, boot_good = _boot_pair(BOOT_SEED, BOOT_KID, verified=True)
    tup = _db_row_tuple(auth)
    fake_store = _FakeStore({auth.id: tup}, {BOOT_KID: boot_good}, typed_records=True)
    settings = _settings(stage_d_heartbeat_enabled=True)
    app_client = _app_client(settings)
    owner = _StatefulOwner()
    door_client = _SyncFrontDoorClient(
        lambda _b: (DOOR_ADDR,),
        timeout_seconds=FRONT_DOOR_HANG_GUARD_SECONDS,
        clock=_fixed_clock,
        transport=httpx.MockTransport(owner.handle),
    )

    steps: list[dict[str, Any]] = []
    try:
        with (
            _patched_catalog(catalog_endpoints),
            mock.patch.object(gateway, "STORE", fake_store),
            mock.patch.object(gateway, "typed_billing_store", lambda _s: fake_store),
            mock.patch.object(gateway, "_fastpath_front_door", lambda _cfg: door_client),
        ):
            for step_name, req_dict in step_specs:
                wire_body = json.dumps(req_dict, separators=(",", ":")).encode("utf-8")
                parsed_req = GatewayHeartbeatRequest.model_validate_json(wire_body)
                canonical_body = json.dumps(
                    parsed_req.model_dump(exclude_none=True),
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                expected_hash = fh.heartbeat_digest(canonical_body).hex()
                expected_hash_b64 = base64.b64encode(bytes.fromhex(expected_hash)).decode("ascii")
                req_id = f"hb-{auth.id}-s{int(parsed_req.seq)}"
                assert 1 <= len(req_id) <= 64 and all(c.isalnum() or c in "-_" for c in req_id), (name, step_name, req_id)
                if owner.held_seq == int(parsed_req.seq) and owner.held_hash == expected_hash_b64:
                    # Give replays a distinct candidate deadline so tests verify
                    # that the owner returns the original expiry.
                    step_deadline = (
                        DEADLINE if owner.held_deadline == DEADLINE_ABOVE_HALF_MS else DEADLINE_ABOVE_HALF_MS
                    )
                else:
                    step_deadline = DEADLINE_ABOVE_HALF_MS if int(parsed_req.seq) % 2 == 0 else DEADLINE
                owner.next_deadline = step_deadline
                calls_before = len(owner.calls)
                resp = app_client.post(
                    "/internal/gateway/heartbeat",
                    content=wire_body,
                    headers=_request_headers_bytes([_boot_header(priv_good, BOOT_KID, wire_body)], req_id),
                )
                response_body, response_headers = _capture_response_headers(resp)
                assert response_headers.get("x-trustedrouter-request-id") == req_id, (name, step_name, response_headers)
                payload = json.loads(response_body)

                if resp.status_code != 200:
                    assert isinstance(payload, dict) and "error" in payload, (name, step_name, resp.status_code, payload)
                    err = payload["error"]
                    refusal_by = response_headers.get(gateway.HEARTBEAT_REFUSAL_BY_HEADER.lower(), "")
                    reason = str(err.get("reason", ""))
                    assert reason != "", (name, step_name, resp.status_code, err)
                    expect: dict[str, Any] = {
                        "accepted": False,
                        "status": resp.status_code,
                        "reason": reason,
                        "refusal_by": refusal_by,
                        "canonical_hash": expected_hash,
                        "response_body": response_body,
                        "response_headers": response_headers,
                    }
                    if refusal_by == "owner":
                        assert len(owner.calls) == calls_before + 1, (name, step_name)
                        owner_req = owner.calls[-1]
                        assert owner_req["Hash"] == base64.b64encode(bytes.fromhex(expected_hash)).decode("ascii")
                        expect["owner_ask"] = _owner_ask_record(owner_req)
                        pure = evaluate_heartbeat_pure(
                            auth,
                            seq=int(parsed_req.seq),
                            selected_endpoint_id=parsed_req.selected_endpoint_id,
                            usage=parsed_req.usage.canonical_counts(),
                            stream=parsed_req.stream,
                        )
                        assert pure.accepted and pure.cap_micro is not None and pure.running_micro is not None
                        clamped = min(int(pure.running_micro), int(pure.cap_micro))
                        assert int(owner_req["Running"]) == clamped, (name, step_name)
                        pre_owner: dict[str, Any] = {
                            "accepted": True,
                            "status": 200,
                            "reason": "",
                            "refusal_by": "",
                            "canonical_hash": expected_hash,
                            "seq": int(parsed_req.seq),
                            "cap_micro": int(pure.cap_micro),
                            "running_micro": int(pure.running_micro),
                            "clamped_running": clamped,
                        }
                    else:
                        assert len(owner.calls) == calls_before, (name, step_name)
                        pre_owner = {
                            "accepted": False,
                            "status": resp.status_code,
                            "reason": reason,
                            "refusal_by": refusal_by,
                            "canonical_hash": expected_hash,
                        }
                else:
                    assert payload["accepted"] is True
                    assert len(owner.calls) == calls_before + 1, (name, step_name)
                    owner_req = owner.calls[-1]
                    running_micro = int(payload["running_micro"])
                    cap_micro = int(payload["cap_micro"])
                    clamped = min(running_micro, cap_micro)
                    assert int(owner_req["Running"]) == clamped, (name, step_name)
                    assert owner_req["Hash"] == base64.b64encode(bytes.fromhex(expected_hash)).decode("ascii")
                    pre_owner = {
                        "accepted": True,
                        "status": 200,
                        "reason": "",
                        "refusal_by": "",
                        "canonical_hash": expected_hash,
                        "seq": int(payload["seq"]),
                        "cap_micro": cap_micro,
                        "running_micro": running_micro,
                        "clamped_running": clamped,
                    }
                    expect = {
                        **pre_owner,
                        "expires_at_ms": int(payload["expires_at_ms"]),
                        "response_body": response_body,
                        "response_headers": response_headers,
                        "owner_ask": _owner_ask_record(owner_req),
                    }

                steps.append({
                    "name": step_name,
                    "request_headers": {"X-Request-Id": req_id},
                    "request_body": wire_body.decode("utf-8"),
                    "boot": {"state": "verified", "kid": BOOT_KID},
                    "owner_deadline": step_deadline,
                    "expect": expect,
                    "pre_owner": pre_owner,
                })
    finally:
        door_client.close()

    return {
        "name": name,
        "catalog_endpoints": [
            {"id": ep.id, "provider": ep.provider, "model_id": ep.model_id} for ep in catalog_endpoints
        ],
        "row": _serialize_row(tup),
        "steps": steps,
    }


def _build_stream_cases() -> list[dict[str, Any]]:
    """Whole multi-heartbeat streams run through Python's real handler on open
    second-marked rows: for each kind of provider covered by the vectors (Claude's
    count their cached tokens apart, and the enclave adds them to the input), all five section 8.1 item 2 streams (under estimate, prompt
    overrun, fallback before first heartbeat, usage arriving in steps, and
    retried at every heartbeat), plus an initial seq-2 gap stream."""
    all_eps = [
        OPENAI_EP,
        ANTHROPIC_EP,
        AZURE_CLAUDE_OPUS_EP,
        AZURE_OPENAI_EP,
        BEDROCK_CLAUDE_EP,
        VERTEX_CLAUDE_EP,
    ]
    cases: list[dict[str, Any]] = []

    # The last word: whether it is Claude, at Claude's prices.
    conventions: list[tuple[str, ModelEndpoint, ModelEndpoint, bool]] = [
        ("openai", OPENAI_EP, AZURE_OPENAI_EP, False),
        ("anthropic", ANTHROPIC_EP, OPENAI_EP, True),
        ("azure_claude_5_6", AZURE_CLAUDE_OPUS_EP, AZURE_OPENAI_EP, True),
        ("bedrock_claude", BEDROCK_CLAUDE_EP, OPENAI_EP, True),
        ("vertex_claude", VERTEX_CLAUDE_EP, OPENAI_EP, True),
    ]

    for conv_name, ep, fallback_primary, claude in conventions:
        base_in = 60
        overrun_in = 150 if claude else 160
        step_in = 90 if claude else 70
        step_cache_read = 20 if claude else 15
        step_cache_create = 10 if claude else 5

        # 1. Under its estimate: prompt under limit, running total under cap at every step.
        a_under = _auth(
            f"gwa-s-{conv_name}-under",
            endpoints=[ep],
            estimated_microdollars=10_000,
            prompt_tokens=100,
            max_output_tokens=100,
        )
        cases.append(_run_stream_case(
            name=f"stream_{conv_name}_under_estimate",
            catalog_endpoints=all_eps,
            auth=a_under,
            step_specs=[
                ("seq1_under_estimate_unclamped", _hb_body(a_under.id, endpoint_id=ep.id, seq=1, elapsed_ms=200, usage={
                    "input_tokens": base_in, "output_tokens": 10,
                    "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5, "reasoning_tokens": 4,
                })),
                ("seq2_growing_under_estimate_unclamped", _hb_body(a_under.id, endpoint_id=ep.id, seq=2, elapsed_ms=500, usage={
                    "input_tokens": base_in, "output_tokens": 25,
                    "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5, "reasoning_tokens": 10,
                })),
                ("seq3_final_under_estimate_unclamped", _hb_body(a_under.id, endpoint_id=ep.id, seq=3, elapsed_ms=800, usage={
                    "input_tokens": base_in, "output_tokens": 45,
                    "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5, "reasoning_tokens": 18,
                })),
            ],
        ))

        # 2. Prompt overruns its estimate: early step under cap (unclamped),
        # growing steps genuinely clamped to cap, then monetary ceiling refusal
        # while still inside the token budget.
        overrun_cap = 1_050 if claude else 200
        mid_out = 45 if claude else 30
        a_over = _auth(
            f"gwa-s-{conv_name}-overrun",
            endpoints=[ep],
            estimated_microdollars=overrun_cap,
            prompt_tokens=100,
            max_output_tokens=100,
        )
        cases.append(_run_stream_case(
            name=f"stream_{conv_name}_prompt_overrun",
            catalog_endpoints=all_eps,
            auth=a_over,
            step_specs=[
                ("seq1_overrun_under_cap_unclamped", _hb_body(a_over.id, endpoint_id=ep.id, seq=1, elapsed_ms=200, usage={
                    "input_tokens": overrun_in, "output_tokens": 10,
                    "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10, "reasoning_tokens": 4,
                })),
                ("seq2_overrun_clamped", _hb_body(a_over.id, endpoint_id=ep.id, seq=2, elapsed_ms=500, usage={
                    "input_tokens": overrun_in, "output_tokens": mid_out,
                    "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10, "reasoning_tokens": 15,
                })),
                ("seq3_at_ceiling_clamped", _hb_body(a_over.id, endpoint_id=ep.id, seq=3, elapsed_ms=800, usage={
                    "input_tokens": overrun_in, "output_tokens": 50,
                    "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10, "reasoning_tokens": 20,
                })),
                ("seq4_exceeds_monetary_ceiling", _hb_body(a_over.id, endpoint_id=ep.id, seq=4, elapsed_ms=1100, usage={
                    "input_tokens": overrun_in, "output_tokens": 51,
                    "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10, "reasoning_tokens": 20,
                })),
            ],
        ))

        # 3. Falls back to a second endpoint before its first heartbeat: row's
        # primary candidate is fallback_primary, stream runs on ep from seq 1,
        # tests owner refusal on switching back to primary, then hits cap.
        fb_cap = 800 if claude else 140
        a_fb = _auth(
            f"gwa-s-{conv_name}-fallback",
            endpoints=[fallback_primary, ep],
            estimated_microdollars=fb_cap,
            prompt_tokens=100,
            max_output_tokens=100,
        )
        cases.append(_run_stream_case(
            name=f"stream_{conv_name}_fallback_before_first_heartbeat",
            catalog_endpoints=all_eps,
            auth=a_fb,
            step_specs=[
                ("seq1_fallback_selected", _hb_body(a_fb.id, endpoint_id=ep.id, seq=1, elapsed_ms=150, usage={
                    "input_tokens": base_in, "output_tokens": 10,
                    "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5, "reasoning_tokens": 4,
                })),
                ("seq2_fallback_growing", _hb_body(a_fb.id, endpoint_id=ep.id, seq=2, elapsed_ms=400, usage={
                    "input_tokens": base_in, "output_tokens": 30,
                    "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5, "reasoning_tokens": 12,
                })),
                ("seq3_switch_primary_owner_refusal", _hb_body(a_fb.id, endpoint_id=fallback_primary.id, seq=3, elapsed_ms=600, usage={
                    "input_tokens": base_in, "output_tokens": 35,
                    "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5, "reasoning_tokens": 14,
                })),
                ("seq3_fallback_exceeds_monetary_cap", _hb_body(a_fb.id, endpoint_id=ep.id, seq=3, elapsed_ms=700, usage={
                    "input_tokens": base_in, "output_tokens": 50,
                    "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5, "reasoning_tokens": 20,
                })),
            ],
        ))

        # 4. Usage arriving in steps: strictly growing usage across steps with
        # a sequence gap, a stale-seq owner refusal, and ending at token budget.
        max_step_out = 60 if claude else 80
        mid_step_out = 35 if claude else 40
        stale_out = 45 if claude else 50
        a_steps = _auth(
            f"gwa-s-{conv_name}-steps",
            endpoints=[ep],
            estimated_microdollars=10_000,
            prompt_tokens=100,
            max_output_tokens=50,
        )
        cases.append(_run_stream_case(
            name=f"stream_{conv_name}_usage_in_steps",
            catalog_endpoints=all_eps,
            auth=a_steps,
            step_specs=[
                ("seq1_step1", _hb_body(a_steps.id, endpoint_id=ep.id, seq=1, elapsed_ms=200, usage={
                    "input_tokens": step_in, "output_tokens": 15,
                    "cache_read_input_tokens": step_cache_read, "cache_creation_input_tokens": step_cache_create,
                    "reasoning_tokens": 5,
                })),
                ("seq2_step2_growing", _hb_body(a_steps.id, endpoint_id=ep.id, seq=2, elapsed_ms=500, usage={
                    "input_tokens": step_in, "output_tokens": mid_step_out,
                    "cache_read_input_tokens": step_cache_read, "cache_creation_input_tokens": step_cache_create,
                    "reasoning_tokens": 15,
                })),
                ("seq4_step3_gap_growing", _hb_body(a_steps.id, endpoint_id=ep.id, seq=4, elapsed_ms=900, usage={
                    "input_tokens": step_in, "output_tokens": max_step_out,
                    "cache_read_input_tokens": step_cache_read, "cache_creation_input_tokens": step_cache_create,
                    "reasoning_tokens": 25,
                })),
                ("seq3_stale_owner_refusal", _hb_body(a_steps.id, endpoint_id=ep.id, seq=3, elapsed_ms=700, usage={
                    "input_tokens": step_in, "output_tokens": stale_out,
                    "cache_read_input_tokens": step_cache_read, "cache_creation_input_tokens": step_cache_create,
                    "reasoning_tokens": 18,
                })),
                ("seq5_exceeds_token_budget", _hb_body(a_steps.id, endpoint_id=ep.id, seq=5, elapsed_ms=1100, usage={
                    "input_tokens": step_in, "output_tokens": max_step_out + 1,
                    "cache_read_input_tokens": step_cache_read, "cache_creation_input_tokens": step_cache_create,
                    "reasoning_tokens": 25,
                })),
            ],
        ))

        # 5. Retried at each heartbeat: every single heartbeat from seq 1 to
        # end is sent twice in succession with identical payload and digest.
        a_retry = _auth(
            f"gwa-s-{conv_name}-retry",
            endpoints=[ep],
            estimated_microdollars=10_000,
            prompt_tokens=100,
            max_output_tokens=100,
        )
        r1 = _hb_body(a_retry.id, endpoint_id=ep.id, seq=1, elapsed_ms=200, usage={
            "input_tokens": base_in, "output_tokens": 10,
            "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5, "reasoning_tokens": 4,
        })
        r2 = _hb_body(a_retry.id, endpoint_id=ep.id, seq=2, elapsed_ms=500, usage={
            "input_tokens": base_in, "output_tokens": 25,
            "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5, "reasoning_tokens": 10,
        })
        r3 = _hb_body(a_retry.id, endpoint_id=ep.id, seq=3, elapsed_ms=800, usage={
            "input_tokens": base_in, "output_tokens": 45,
            "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5, "reasoning_tokens": 18,
        })
        cases.append(_run_stream_case(
            name=f"stream_{conv_name}_retried_each_heartbeat",
            catalog_endpoints=all_eps,
            auth=a_retry,
            step_specs=[
                ("seq1_initial", r1),
                ("seq1_replay", r1),
                ("seq2_initial", r2),
                ("seq2_replay", r2),
                ("seq3_initial", r3),
                ("seq3_replay", r3),
            ],
        ))

    # Initial gap: first heartbeat arrives at seq 2 -> pre-owner accepts, owner refuses endpoint_mismatch.
    a_gap = _auth("gwa-s-init-gap", endpoints=[OPENAI_EP], estimated_microdollars=1_000, prompt_tokens=100, max_output_tokens=50)
    cases.append(_run_stream_case(
        name="stream_first_heartbeat_gap_seq_2",
        catalog_endpoints=all_eps,
        auth=a_gap,
        step_specs=[
            ("seq2_first_heartbeat_gap", _hb_body(a_gap.id, seq=2, elapsed_ms=250, usage={"input_tokens": 40, "output_tokens": 10})),
        ],
    ))

    # Usage regression: seq 1 accepted, seq 2 lowers output tokens -> pre-owner accepts, owner refuses usage_regression.
    a_reg = _auth("gwa-s-usage-regression", endpoints=[OPENAI_EP], estimated_microdollars=1_000, prompt_tokens=100, max_output_tokens=50)
    cases.append(_run_stream_case(
        name="stream_usage_regression",
        catalog_endpoints=all_eps,
        auth=a_reg,
        step_specs=[
            ("seq1_initial", _hb_body(a_reg.id, seq=1, elapsed_ms=200, usage={"input_tokens": 40, "output_tokens": 20})),
            ("seq2_usage_regression_owner_refusal", _hb_body(a_reg.id, seq=2, elapsed_ms=400, usage={"input_tokens": 40, "output_tokens": 10})),
        ],
    ))
    # A cache count that comes after the prompt: no count falls and the charge does, since those
    # tokens move to the cheaper cached rate. The owner takes the lower charge.
    a_late = _auth(
        "gwa-s-late-cache-count", endpoints=[TIERED_CLAUDE_EP], estimated_microdollars=1_000, prompt_tokens=100,
        max_output_tokens=50,
    )
    late = _hb_body(a_late.id, endpoint_id=ANTHROPIC_ENDPOINT, seq=2, elapsed_ms=400, usage={
        "input_tokens": 100, "output_tokens": 15, "cache_read_input_tokens": 80,
    })
    cases.append(_run_stream_case(
        name="stream_claude_late_cache_count",
        catalog_endpoints=[TIERED_CLAUDE_EP],
        auth=a_late,
        step_specs=[
            ("seq1_uncached", _hb_body(a_late.id, endpoint_id=ANTHROPIC_ENDPOINT, seq=1, elapsed_ms=200, usage={
                "input_tokens": 100, "output_tokens": 10,
            })),
            ("seq2_lower_charge", late),
            ("seq2_lower_charge_replay", late),
        ],
    ))
    return cases


def _build_body_read_timeout() -> dict[str, Any]:
    """Drive Python's real HTTP middleware stack for a stalled upload 408 with
    X-Request-Id, advancing the loop clock instead of waiting in real time."""
    req_id = "hb-42"
    app = _create_app(_settings())
    timeout_seconds = float(Settings.model_fields["request_body_read_timeout_seconds"].default)

    async def _drive() -> tuple[int, bytes, list[tuple[bytes, bytes]]]:
        loop = asyncio.get_running_loop()
        now = 100.0
        calls = 0
        status = 0
        raw_headers: list[tuple[bytes, bytes]] = []
        chunks: list[bytes] = []

        async def receive() -> dict[str, Any]:
            nonlocal calls, now
            calls += 1
            if calls == 1:
                now += timeout_seconds + 1.0
                return {"type": "http.request", "body": b"{", "more_body": True}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status, raw_headers
            if message["type"] == "http.response.start":
                status = int(message["status"])
                raw_headers = list(message.get("headers") or ())
            elif message["type"] == "http.response.body":
                chunks.append(bytes(message.get("body") or b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/internal/gateway/heartbeat",
            "raw_path": b"/internal/gateway/heartbeat",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"content-length", b"100"),
                (b"x-trustedrouter-internal-token", INTERNAL_TOKEN.encode("ascii")),
                (b"x-request-id", req_id.encode("ascii")),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }
        with mock.patch.object(loop, "time", lambda: now):
            await app(scope, receive, send)
        return status, b"".join(chunks), raw_headers

    status, raw_body, raw_headers = _App._loop.run_until_complete(_drive())
    headers: dict[str, str] = {}
    for raw_name, raw_value in raw_headers:
        name = raw_name.decode("latin-1").lower()
        if name in OMITTED_RESPONSE_HEADERS:
            continue
        assert name not in headers, f"duplicate response header {name}"
        headers[name] = raw_value.decode("latin-1")
    assert status == 408, (status, raw_body, headers)
    assert headers.get("content-type") == "application/json", headers
    assert int(headers["content-length"]) == len(raw_body), (headers, len(raw_body))
    assert headers.get("connection") == "close", headers
    assert headers.get("x-trustedrouter-request-id") == req_id, headers
    return {
        "request_headers": {"X-Request-Id": req_id},
        "status": status,
        "response_body": raw_body.decode("utf-8"),
        "response_headers": dict(sorted(headers.items())),
    }


def render() -> str:
    payload = {
        "generator": GENERATOR,
        "max_request_body_bytes": int(_settings().max_request_body_bytes),
        "omitted_response_headers": list(OMITTED_RESPONSE_HEADERS),
        "body_read_timeout": _build_body_read_timeout(),
        "hash_cases": _build_hash_cases(),
        "verdict_cases": _build_verdict_cases(),
        "pure_cases": _build_pure_cases(),
        "row_cases": _build_row_cases(),
        "pass_cases": _build_pass_cases(),
        "stream_cases": _build_stream_cases(),
    }
    return json.dumps(payload, indent=1, sort_keys=True) + "\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
