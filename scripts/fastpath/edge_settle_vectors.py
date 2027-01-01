"""Golden edge async-v1 marked settles, run through the real router handler.

Each case runs ``async_settle_handler.handle`` on a real signed body with the
store (backed by the real ``read_gateway_authorization``), catalog, outbox and
front-door HTTP transport stood in for. Good cases record the exact bytes
Python sent to ``POST /v1/settle``, the unpacked fields of the front door
request, and the exact HTTP 200 body Python answered the gateway with. Refused
cases change one fact at a time from a good row or ticket and record which rule
of Python's refused the settle (with zero calls to ``POST /v1/settle``).

``tests/test_fastpath_edge_settle_vectors.py`` holds
``fastpath/testdata/edge_settles_v1.json`` to this script.

    uv run python scripts/fastpath/edge_settle_vectors.py
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import datetime as dt
import hashlib
import itertools
import json
import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.cloud.spanner_v1 import param_types
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import trusted_router.async_settle_timing as timing  # noqa: E402
import trusted_router.billing_snapshot as billing  # noqa: E402
import trusted_router.catalog as catalog  # noqa: E402
import trusted_router.storage_gcp_io as storage_gcp_io  # noqa: E402
import trusted_router.storage_gcp_request_records as request_records  # noqa: E402
from trusted_router import config as tr_config  # noqa: E402
from trusted_router.async_settle_ticket import PURPOSE, TicketSigner  # noqa: E402
from trusted_router.catalog_data import Model, ModelEndpoint, Provider  # noqa: E402
from trusted_router.config import Settings  # noqa: E402
from trusted_router.detached_jws import TrustedKey, b64encode  # noqa: E402
from trusted_router.provider_contracts import provider_input_excludes_cache  # noqa: E402
from trusted_router.routes.internal import gateway  # noqa: E402
from trusted_router.schemas import GatewayAuthorizeRequest  # noqa: E402
from trusted_router.services import (  # noqa: E402
    async_settle_handler,
    fastpath_frontdoor,
    fastpath_marked,
    fastpath_settle,
    settle_outbox_apply,
)
from trusted_router.services.async_settle import (  # noqa: E402
    Admission,
    AdmissionCache,
    DrainHealth,
    Runtime,
    sign_ticket,
)
from trusted_router.stage_d import (  # noqa: E402
    MESSAGES_SNAPSHOT_REASON,
    NOT_STREAMING_SNAPSHOT_REASON,
    canonical_pricing_snapshot,
    endpoint_pricing_document,
)
from trusted_router.storage_codec import json_body  # noqa: E402
from trusted_router.storage_gcp_request_records import (  # noqa: E402
    AUTHORIZATION_READ_TYPED_COLUMNS,
    AuthorizationDataError,
    _authorization_payload_json,
    read_gateway_authorization,
)
from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED  # noqa: E402
from trusted_router.storage_models import (  # noqa: E402
    GatewayAuthorization,
    SettleOutboxRow,
    generation_id_for_authorization,
)
from trusted_router.types import UsageType  # noqa: E402

OUTPUT = ROOT / "fastpath" / "testdata" / "edge_settles_v1.json"

WORKSPACE_ID = "ws-vec-1"
KEY_HASH = "key-vec-1"
BOOT_KID = "boot-vec-1"
LEASE_ID = "lease-vec-1"
ENVELOPE = "ENVELOPE|streams"
CREATED_AT = "2026-10-14T12:00:00Z"
END_OF_LIFE = "2026-10-14T14:00:00Z"
NOW = int(dt.datetime(2026, 10, 14, 12, 0, 0, tzinfo=dt.UTC).timestamp())
TICKET_SEED = bytes.fromhex("22" * 32)

PROVIDER_SLUG = "fixture-provider"
PROVIDER_NAME = "Fixture Provider"
MODEL_ID = "fixture-lab/model-v1"
ENDPOINT_ID = f"{MODEL_ID}@{PROVIDER_SLUG}/prepaid"

ALT_PROVIDER_SLUG = "other-provider"
ALT_PROVIDER_NAME = "Other Provider"
ALT_MODEL_ID = "other-lab/model@v2"
ALT_ENDPOINT_ID = f"{ALT_MODEL_ID}@{ALT_PROVIDER_SLUG}/prepaid"

THIRD_MODEL_ID = "third-lab/model-v3"
THIRD_ENDPOINT_ID = f"{THIRD_MODEL_ID}@{PROVIDER_SLUG}/prepaid"

ANTHROPIC_PROVIDER_SLUG = "anthropic"
ANTHROPIC_PROVIDER_NAME = "Anthropic"
ANTHROPIC_MODEL_ID = "anthropic/claude-sonnet-4"
ANTHROPIC_ENDPOINT_ID = f"{ANTHROPIC_MODEL_ID}@{ANTHROPIC_PROVIDER_SLUG}/prepaid"

BEDROCK_PROVIDER_SLUG = "amazon-bedrock"
BEDROCK_PROVIDER_NAME = "Amazon Bedrock"
BEDROCK_MODEL_ID = "anthropic/claude-3-7-sonnet"
BEDROCK_ENDPOINT_ID = f"{BEDROCK_MODEL_ID}@{BEDROCK_PROVIDER_SLUG}/prepaid"

ROW_COLUMNS: tuple[str, ...] = (
    "authorization_id",
    "workspace_id",
    "key_hash",
    "reservation_id",
    "model_id",
    "provider",
    "usage_type",
    "estimated_microdollars",
    "settled",
    "created_at",
    "payload",
    *AUTHORIZATION_READ_TYPED_COLUMNS,
)


def _endpoint(
    model_id: str,
    provider: str,
    *,
    prompt_rate: int = 1_000_000,
    completion_rate: int = 2_000_000,
    request_fee: int = 0,
) -> ModelEndpoint:
    return ModelEndpoint(
        id=f"{model_id}@{provider}/prepaid",
        model_id=model_id,
        provider=provider,
        usage_type="Credits",
        upstream_id=model_id.split("/")[-1],
        supported_parameters=("max_tokens",),
        prompt_price_microdollars_per_million_tokens=prompt_rate,
        completion_price_microdollars_per_million_tokens=completion_rate,
        request_price_microdollars=request_fee,
        published_prompt_price_microdollars_per_million_tokens=prompt_rate,
        published_completion_price_microdollars_per_million_tokens=completion_rate,
    )


def _provider(slug: str, name: str) -> Provider:
    return Provider(
        slug=slug,
        name=name,
        supports_chat=True,
        supports_prepaid=True,
        supports_byok=True,
    )


def _model(model_id: str, provider: str) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        provider=provider,
        context_length=128_000,
        prepaid_available=True,
        byok_available=True,
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=2_000_000,
        published_prompt_price_microdollars_per_million_tokens=1_000_000,
        published_completion_price_microdollars_per_million_tokens=2_000_000,
    )


BASE_ENDPOINT = _endpoint(MODEL_ID, PROVIDER_SLUG)
ALT_ENDPOINT = _endpoint(ALT_MODEL_ID, ALT_PROVIDER_SLUG, prompt_rate=1_500_000, completion_rate=3_000_000)
THIRD_ENDPOINT = _endpoint(THIRD_MODEL_ID, PROVIDER_SLUG)
ANTHROPIC_ENDPOINT = _endpoint(ANTHROPIC_MODEL_ID, ANTHROPIC_PROVIDER_SLUG)
BEDROCK_ENDPOINT = _endpoint(BEDROCK_MODEL_ID, BEDROCK_PROVIDER_SLUG)
FREE_ENDPOINT = _endpoint(
    MODEL_ID,
    PROVIDER_SLUG,
    prompt_rate=0,
    completion_rate=0,
)
FREE_ANTHROPIC_ENDPOINT = _endpoint(
    ANTHROPIC_MODEL_ID,
    ANTHROPIC_PROVIDER_SLUG,
    prompt_rate=0,
    completion_rate=0,
)
MIN_CHARGE_ENDPOINT = _endpoint(
    MODEL_ID,
    PROVIDER_SLUG,
    prompt_rate=1,
    completion_rate=0,
)
MAX_INT = (1 << 63) - 1


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "environment": "test",
        "service_surface": "combined",
        "sentry_dsn": None,
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": WORKSPACE_ID,
        "fastpath_full_record": True,
        "fastpath_marked_settles": True,
        "settle_outbox_enabled": True,
        "async_settle_enabled": True,
        "async_settle_admission_enabled": True,
        "async_settle_decide_route": True,
        "async_settle_protection": True,
        "async_settle_pilot_workspaces": WORKSPACE_ID,
        "async_settle_fastpath_overlap_workspaces": WORKSPACE_ID,
    }
    values.update(overrides)
    clean_env = {name: value for name, value in os.environ.items() if not name.upper().startswith("TR_")}
    with (
        mock.patch.dict(os.environ, clean_env, clear=True),
        mock.patch.object(tr_config, "_running_under_pytest", lambda: True),
    ):
        return Settings(**values)


def _signer() -> TicketSigner:
    private = Ed25519PrivateKey.from_private_bytes(TICKET_SEED)
    public_raw = private.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    trusted = TrustedKey(
        "edge-vec-kid",
        PURPOSE,
        b64encode(public_raw),
        "router-fixture",
        "router-settlement",
    )
    return TicketSigner(private, trusted)


def _runtime() -> Runtime:
    cache = AdmissionCache(lambda _ws: Admission(0, 2), clock=lambda: 10.0)
    cache.health = DrainHealth(10.0, 0)
    return Runtime(_signer(), cache, "us-central1", 1)


def _fingerprint(workspace_id: str, key_hash: str, idempotency_key: str, model_id: str) -> str:
    request, _ = gateway._gateway_authorize_body(
        GatewayAuthorizeRequest(
            model=model_id,
            estimated_input_tokens=40,
            max_output_tokens=30,
            api_key_hash=key_hash,
        )
    )
    return gateway._gateway_authorize_fingerprint(
        workspace_id=workspace_id,
        key_hash=key_hash,
        body=request,
        idempotency_key=idempotency_key,
    )


def _pricing_doc(endpoints: list[ModelEndpoint], *, tiered: bool = False) -> dict[str, Any]:
    doc = endpoint_pricing_document(endpoints)
    if tiered:
        first = doc["candidates"][0]
        doc = {
            **doc,
            "candidates": [
                {
                    **first,
                    "tiers": [
                        {"max_prompt_tokens": 100, "rates": dict(first["rates"])},
                        {
                            "max_prompt_tokens": None,
                            "rates": {
                                **first["rates"],
                                "input_micro_per_million": first["rates"]["input_micro_per_million"] * 2,
                            },
                        },
                    ],
                },
                *doc["candidates"][1:],
            ],
        }
    return doc


def _billing_snapshot(endpoints: list[ModelEndpoint], *, tiered: bool = False) -> billing.BillingSnapshot:
    candidates: list[dict[str, Any]] = []
    for idx, ep in enumerate(endpoints):
        prompt = ep.prompt_price_microdollars_per_million_tokens
        rates = {
            "input_micro_per_million": prompt,
            "cached_input_micro_per_million": prompt // 2,
            "cache_creation_micro_per_million": (prompt * 5) // 4,
            "output_micro_per_million": ep.completion_price_microdollars_per_million_tokens,
        }
        tiers: list[dict[str, Any]] = []
        if tiered and idx == 0:
            tiers = [
                {"max_prompt_tokens": 100, "rates": dict(rates)},
                {
                    "max_prompt_tokens": None,
                    "rates": {**rates, "input_micro_per_million": rates["input_micro_per_million"] * 2},
                },
            ]
        prompt_conv = (
            "excludes_cache"
            if provider_input_excludes_cache(ep.provider, ep.model_id)
            else "includes_cache"
        )
        candidates.append(
            {
                "endpoint_id": ep.id,
                "provider": ep.provider,
                "model_id": ep.model_id,
                "usage_type": "Credits",
                "price_history_version": 1,
                "rates": rates,
                "tiers": tiers,
                "request_fee_micro": ep.request_price_microdollars or 0,
                "rounding": "half_up_per_million",
                "prompt_convention": prompt_conv,
                "output_convention": "includes_reasoning",
            }
        )
    doc = {
        "v": 1,
        "kind": "credits_endpoint",
        "candidates": candidates,
        "minimum_charge": "one_micro_if_positive",
        "charge_cap": None,
        "tier_basis": "total_prompt",
        "tier_boundary": "inclusive",
        "tier_fallback": "last_tier",
    }
    return billing.parse_snapshot(json.dumps(doc))


def _auth(
    auth_id: str,
    *,
    endpoints: list[ModelEndpoint] | None = None,
    tiered: bool = False,
    **overrides: Any,
) -> GatewayAuthorization:
    eps = endpoints if endpoints is not None else [BASE_ENDPOINT]
    first = eps[0]
    workspace_id = overrides.get("workspace_id", WORKSPACE_ID)
    key_hash = overrides.get("key_hash", KEY_HASH)
    idem_key = overrides.get("idempotency_key", f"idem-{auth_id}")
    values: dict[str, Any] = {
        "id": auth_id,
        "workspace_id": workspace_id,
        "key_hash": key_hash,
        "model_id": first.model_id,
        "provider": first.provider,
        "usage_type": UsageType.CREDITS,
        "estimated_microdollars": 1_000,
        "credit_reservation_id": f"res-{auth_id}",
        "created_at": CREATED_AT,
        "requested_model_id": None,
        "candidate_model_ids": [ep.model_id for ep in eps],
        "region": None,
        "endpoint_id": first.id,
        "candidate_endpoint_ids": [ep.id for ep in eps],
        "idempotency_key": idem_key,
        "idempotency_fingerprint": _fingerprint(workspace_id, key_hash, idem_key or "", first.model_id),
        "invocation_nonce": f"nonce-{auth_id}",
        "stage_d_boot_kid": BOOT_KID,
        "stage_d_reason": "ok",
        "stage_d_prompt_tokens": 40,
        "stage_d_max_output_tokens": 30,
        "pricing_snapshot": canonical_pricing_snapshot(_pricing_doc(eps, tiered=tiered)),
        "fastpath_envelope": ENVELOPE,
        "fastpath_end_of_life": END_OF_LIFE,
        "heartbeat_seq": 0,
        "lease_mark": "settle",
        "lease_id": LEASE_ID,
    }
    values.update(overrides)
    return GatewayAuthorization(**values)


def _db_row_from_auth(
    auth: GatewayAuthorization,
    *,
    beats: dict[str, Any] | None = None,
    created_at_dt: dt.datetime | None = None,
    zero_reap_at_dt: dt.datetime | None = None,
    payload_override: str | None = None,
    col_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = _authorization_payload_json(auth) if payload_override is None else payload_override
    created = created_at_dt if created_at_dt is not None else dt.datetime.fromisoformat(auth.created_at)
    row: dict[str, Any] = {
        "authorization_id": auth.id,
        "workspace_id": auth.workspace_id,
        "key_hash": auth.key_hash,
        "reservation_id": auth.credit_reservation_id,
        "model_id": auth.model_id,
        "provider": auth.provider,
        "usage_type": str(auth.usage_type),
        "estimated_microdollars": int(auth.estimated_microdollars),
        "settled": bool(auth.settled),
        "created_at": created,
        "payload": payload,
        "idempotency_fingerprint": auth.idempotency_fingerprint,
        "finalization_outcome": auth.finalization_outcome,
        "finalized_cost_microdollars": auth.finalized_cost_microdollars,
        "started_at": None,
        "heartbeat_seq": auth.heartbeat_seq,
        "heartbeat_at": None,
        "heartbeat_hash": None,
        "selected_endpoint_id": None,
        "delivered_usage": None,
        "pricing_snapshot": auth.pricing_snapshot,
        "stage_d_boot_kid": auth.stage_d_boot_kid,
        "invocation_nonce": auth.invocation_nonce,
        "gateway_request_id": auth.gateway_request_id,
        "zero_reap_at": zero_reap_at_dt,
        "finalized_generation_id": auth.finalized_generation_id if zero_reap_at_dt is not None else None,
        "lease_mark": auth.lease_mark,
        "lease_id": auth.lease_id,
    }
    if beats:
        row.update(beats)
    if col_overrides:
        row.update(col_overrides)
    return row


def _format_ts(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    normalized = value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)
    utc = normalized.astimezone(dt.UTC)
    finer = getattr(value, "nanosecond", 0) % 1000
    if finer:
        base = utc.isoformat(timespec="microseconds").removesuffix("+00:00")
        return f"{base}{finer:03d}Z"
    return utc.isoformat().replace("+00:00", "Z")


def _export_row(db_row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in ROW_COLUMNS:
        val = db_row.get(col)
        if col in ("created_at", "started_at", "heartbeat_at", "zero_reap_at"):
            out[col] = _format_ts(val)
        else:
            out[col] = val
    return out


class _OneRow:
    """Spanner reader that serves one authorization row in read_gateway_authorization order."""

    def __init__(self, row: dict[str, Any]) -> None:
        self._row = row

    def execute_sql(self, _sql: str, **_kwargs: Any) -> list[tuple[Any, ...]]:
        return [tuple(self._row.get(col) for col in ROW_COLUMNS)]


class _InlineFrontDoorClient(fastpath_frontdoor.FrontDoorClient):
    """Runs the mock front door inline so no background thread or wall wait is used."""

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
        raw_bytes = bytes(request.content)
        body = json.loads(raw_bytes.decode("utf-8"))
        sent.append({"path": request.url.path, "raw": raw_bytes, "body": body})
        full_bytes = base64.b64decode(body["Full"])
        digest = base64.b64encode(hashlib.sha256(full_bytes).digest()).decode("ascii")
        return httpx.Response(
            200,
            json={
                "Status": "won",
                "Kind": "settle",
                "Charge": int(body["Charge"]),
                "Digest": digest,
            },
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


# Refusal stages observed before the authorization row is read (Go Read stage).
READ_STAGE_REASONS: dict[str, set[str]] = {
    "parse": {"body"},
    "verify": {
        "ticket_form",
        "ticket_signature",
        "ticket_claims",
        "ticket_audience",
        "refund",
        "ticket_binding",
        "snapshot_hash",
    },
    "exclusion": {"excluded"},
    "decide_off": {"decide_off"},
    "price": {"price", "usage"},
    "intent": {"body"},
    "ticket_expired": {"ticket_expired"},
    "verify_ticket": {"ticket_epoch", "journal_region", "ticket_audience"},
    "policy_disabled": {"no_rules"},
}

# Refusal stages observed after the authorization row is read (Go Compose stage).
ROW_STAGE_REASONS: dict[str, set[str]] = {
    "unmarked": {"not_marked"},
    "read_row": {"not_as_written"},
    "ticketed_row": {"not_the_tickets"},
    "let_in": {"not_let_in"},
    "settled": {"settled"},
    "record": {"unrecordable", "record_too_large"},
    "policy_not_taken": {"not_taken"},
}

# Refusal stages where Python stopped before intent() returned a SettleOutboxRow.
# Vectors at these stages carry settle=None instead of facts copied from the request.
NO_INTENT_REFUSAL_STAGES: frozenset[str] = frozenset({
    "parse",
    "verify",
    "exclusion",
    "decide_off",
    "price",
    "intent",
})


@contextmanager
def _patched_env(
    db_row: dict[str, Any],
    cfg: Settings,
    *,
    providers: dict[str, Provider],
    models: dict[str, Model],
    endpoints: dict[str, ModelEndpoint],
    trace: dict[str, Any] | None = None,
    now: int = NOW,
) -> Iterator[tuple[list[dict[str, Any]], _FakeOutbox]]:
    outbox = _FakeOutbox()
    client, sent = _make_client()
    auth_id = str(db_row["authorization_id"])

    def note_stage(stage: str) -> None:
        if trace is not None and trace.get("stage") is None:
            trace["stage"] = stage

    real_parse = async_settle_handler.parse
    real_verify = async_settle_handler.verify
    real_exclusion = billing.exclusion
    real_evaluate = billing.evaluate
    real_price = async_settle_handler.price
    real_intent = async_settle_handler.intent
    real_verify_ticket = async_settle_handler.verify_ticket
    real_ticketed_row = async_settle_handler._ticketed_row
    real_let_in = async_settle_handler._let_in
    real_marked_settle = fastpath_marked.settle
    real_marked_record = fastpath_settle.marked_record
    real_hold_marked_row = request_records._hold_marked_row
    real_not_as_written = request_records._not_as_written
    real_let_in_as_written = request_records._let_in_as_written
    real_ended_as_written = request_records._ended_as_written
    real_not_admitted_so = request_records.not_admitted_so

    def traced_parse(raw: bytes) -> async_settle_handler.Input:
        try:
            value = real_parse(raw)
        except Exception:
            note_stage("parse")
            raise
        if trace is not None:
            trace["parsed"] = value
        return value

    def traced_verify(
        value: async_settle_handler.Input, runtime: Runtime, kind: str, now: int,
    ) -> Any:
        try:
            claims = real_verify(value, runtime, kind, now)
        except Exception:
            note_stage("verify")
            raise
        if trace is not None:
            trace["claims"] = claims
        return claims

    def traced_exclusion(context: billing.Eligibility, *, allow_decide: bool = True) -> str | None:
        excluded = real_exclusion(context, allow_decide=allow_decide)
        if excluded is not None and trace is not None:
            trace["excluded"] = excluded
        return excluded

    def traced_evaluate(
        snapshot: billing.BillingSnapshot,
        selected_endpoint: str,
        raw: billing.RawUsage,
        observed: billing.Eligibility,
    ) -> billing.Evaluation:
        try:
            result = real_evaluate(snapshot, selected_endpoint, raw, observed)
        except Exception as exc:
            if trace is not None and "evaluated_charge" not in trace and "evaluate_error" not in trace:
                if isinstance(exc, ValidationError):
                    errs = exc.errors()
                    ctx = errs[0].get("ctx") if len(errs) == 1 else None
                    inner = ctx.get("error") if isinstance(ctx, dict) else None
                    if not isinstance(inner, Exception) or not str(inner):
                        raise AssertionError(f"unexpected ValidationError from billing.evaluate: {exc!r}") from exc
                    trace["evaluate_error"] = str(inner)
                elif isinstance(exc, ValueError) and str(exc):
                    trace["evaluate_error"] = str(exc)
                else:
                    raise AssertionError(f"unexpected error from billing.evaluate: {exc!r}") from exc
            raise
        if trace is not None and "evaluated_charge" not in trace and "evaluate_error" not in trace:
            trace["evaluated_charge"] = result.charge_micro
        return result

    def traced_price(value: async_settle_handler.Input) -> int:
        try:
            amount = real_price(value)
        except Exception:
            note_stage("price")
            raise
        if trace is not None:
            trace["priced_charge"] = amount
        return amount

    def traced_intent(*args: Any, **kwargs: Any) -> SettleOutboxRow:
        try:
            row = real_intent(*args, **kwargs)
        except Exception:
            note_stage("intent")
            raise
        if trace is not None:
            trace["intent"] = row
        return row

    def traced_verify_ticket(*args: Any, **kwargs: Any) -> Any:
        try:
            return real_verify_ticket(*args, **kwargs)
        except Exception:
            note_stage("verify_ticket")
            raise

    def traced_hold_marked_row(payload: Any, columns: Any, typed: Any) -> None:
        try:
            real_hold_marked_row(payload, columns, typed)
        except AuthorizationDataError:
            if trace is not None:
                trace["hold_marked_raised"] = True
            raise

    def traced_not_as_written(
        payload: str, decoded: dict[str, Any], row: GatewayAuthorization, columns: Any, typed: Any,
    ) -> list[str]:
        wrong = real_not_as_written(payload, decoded, row, columns, typed)
        if trace is not None:
            trace["not_as_written"] = list(wrong)
        return wrong

    def traced_let_in_as_written(row: GatewayAuthorization) -> bool:
        ok = real_let_in_as_written(row)
        if not ok and trace is not None:
            trace["let_in_as_written_failed"] = True
        return ok

    def traced_ended_as_written(row: GatewayAuthorization, reaped_at_nothing: bool) -> bool:
        ok = real_ended_as_written(row, reaped_at_nothing)
        if not ok and trace is not None:
            trace["ended_as_written_failed"] = True
        return ok

    def traced_not_admitted_so(row: GatewayAuthorization) -> list[str]:
        bad = real_not_admitted_so(row)
        if bad and trace is not None:
            trace["not_admitted_so"] = list(bad)
        return bad

    def get_auth(aid: str) -> GatewayAuthorization | None:
        if trace is not None:
            trace["row_read"] = True
            for key in (
                "hold_marked_raised",
                "not_as_written",
                "let_in_as_written_failed",
                "ended_as_written_failed",
                "not_admitted_so",
            ):
                trace.pop(key, None)
        if aid != auth_id:
            note_stage("row_missing")
            return None
        try:
            row = read_gateway_authorization(_OneRow(db_row), param_types, aid)
        except AuthorizationDataError:
            note_stage("read_row")
            raise
        if row is None:
            note_stage("row_missing")
        return row

    def traced_ticketed_row(claims: Any) -> GatewayAuthorization:
        try:
            return real_ticketed_row(claims)
        except Exception:
            note_stage("ticketed_row")
            raise

    def traced_let_in(authorization: GatewayAuthorization, row: SettleOutboxRow) -> None:
        try:
            real_let_in(authorization, row)
        except Exception:
            note_stage("let_in")
            raise

    def traced_marked_record(*args: Any, **kwargs: Any) -> bytes:
        try:
            return real_marked_record(*args, **kwargs)
        except Exception:
            note_stage("record")
            raise

    def traced_marked_settle(
        fd_client: Any,
        row_store: Any,
        typed_store: Any,
        authorization: GatewayAuthorization,
        intent_row: SettleOutboxRow,
        **kwargs: Any,
    ) -> fastpath_marked.Answer:
        try:
            answer = real_marked_settle(
                fd_client, row_store, typed_store, authorization, intent_row, **kwargs,
            )
        except Exception:
            note_stage("record")
            raise
        if not answer.ours and authorization.settled:
            note_stage("settled")
        return answer

    def fake_enqueue(box: _FakeOutbox, row: SettleOutboxRow, _deadline: float) -> None:
        box.enqueue(row)
        if trace is not None:
            trace["enqueued"] = True

    store = SimpleNamespace(
        _database=object(),
        get_gateway_authorization=get_auth,
        typed_record_zero_reap_settle=lambda aid, **_kw: get_auth(aid),
        record_gateway_outcome=lambda *_a, **_kw: None,
    )
    fake_time = SimpleNamespace(time=lambda: float(now), monotonic=lambda: 0.0)
    with (
        mock.patch.dict(catalog.PROVIDERS, providers, clear=True),
        mock.patch.dict(catalog.MODELS, models, clear=True),
        mock.patch.dict(catalog.MODEL_ENDPOINTS, endpoints, clear=True),
        mock.patch.object(tr_config, "get_settings", lambda: cfg),
        mock.patch.object(billing, "exclusion", traced_exclusion),
        mock.patch.object(billing, "evaluate", traced_evaluate),
        mock.patch.object(fastpath_marked, "settle", traced_marked_settle),
        mock.patch.object(fastpath_settle, "marked_record", traced_marked_record),
        mock.patch.multiple(
            request_records,
            _hold_marked_row=traced_hold_marked_row,
            _not_as_written=traced_not_as_written,
            _let_in_as_written=traced_let_in_as_written,
            _ended_as_written=traced_ended_as_written,
            not_admitted_so=traced_not_admitted_so,
        ),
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
            typed_billing_store=lambda _store=None: store,
            spanner_settle_outbox=lambda: outbox,
            enqueue=fake_enqueue,
            time=fake_time,
            parse=traced_parse,
            verify=traced_verify,
            price=traced_price,
            intent=traced_intent,
            verify_ticket=traced_verify_ticket,
            _ticketed_row=traced_ticketed_row,
            _let_in=traced_let_in,
        ),
        mock.patch.object(timing, "monotonic", lambda: 0.0),
        mock.patch.object(storage_gcp_io, "time", fake_time),
        mock.patch.object(async_settle_handler, "note_refill", lambda *_a, **_kw: None),
        mock.patch.object(async_settle_handler, "note_followups", lambda *_a, **_kw: None),
        mock.patch.object(async_settle_handler, "logger", mock.Mock()),
    ):
        try:
            yield sent, outbox
        finally:
            client.close()


def _signed_settle_request(
    *,
    ticket_auth: GatewayAuthorization,
    snapshot: billing.BillingSnapshot,
    selected_endpoint: str,
    raw_usage: dict[str, int],
    route_type: str,
    streamed: bool,
    rt: Runtime,
    cfg: Settings,
    activity: dict[str, Any] | None = None,
) -> bytes:
    observed = billing.Eligibility(route_type=route_type, streamed=streamed)
    snapshot_hash = billing.canonical_hash(snapshot)
    _eligible, ticket, _status_url = sign_ticket(
        authorization_id=ticket_auth.id,
        workspace_id=ticket_auth.workspace_id,
        key_hash=ticket_auth.key_hash,
        invocation_nonce=ticket_auth.invocation_nonce,
        reservation_id=ticket_auth.credit_reservation_id or "",
        requested=observed,
        digest=snapshot_hash,
        runtime=rt,
        settings=cfg,
        now=NOW,
    )
    raw_model = billing.RawUsage.model_validate(raw_usage)
    evaluated = billing.evaluate(snapshot, selected_endpoint, raw_model, observed)
    gen_id = generation_id_for_authorization(ticket_auth.id)
    terminal_dict = {
        "v": 1,
        "authorization_id": ticket_auth.id,
        "generation_id": gen_id,
        "workspace_id": ticket_auth.workspace_id,
        "key_id": ticket_auth.key_hash,
        "invocation_nonce": ticket_auth.invocation_nonce,
        "billing_authority": "local",
        "journal_region": "us-central1",
        "epoch": 1,
        "snapshot_version": 1,
        "snapshot_hash": snapshot_hash,
        "route_type": route_type,
        "streamed": streamed,
        "terminal_kind": "settle",
        "selected_endpoint": selected_endpoint,
        "usage": evaluated.usage.model_dump(),
        "charge_micro": evaluated.charge_micro,
    }
    body = {
        "billing_snapshot": snapshot.model_dump(mode="json"),
        "settlement_ticket": ticket,
        "raw_usage": raw_usage,
        "observed": observed.model_dump(),
        "terminal": terminal_dict,
    }
    if activity is not None:
        body["activity"] = activity
    return json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _said_of(parsed: async_settle_handler.Input) -> dict[str, Any]:
    """The settle's activity, without what it leaves out."""
    if parsed.activity is None:
        return {}
    said = parsed.activity.model_dump(mode="json", exclude_none=True, exclude={"v", "synthetic"})
    return {"activity": {member: value for member, value in said.items() if value != []}}


def _observed_settle(name: str, trace: dict[str, Any]) -> dict[str, Any]:
    """Build the vector's settle facts strictly from Python's price() and intent() outputs."""
    assert "priced_charge" in trace and "intent" in trace, (name, sorted(trace))
    assert "claims" in trace and "parsed" in trace, (name, sorted(trace))
    priced_charge = int(trace["priced_charge"])
    intent_row: SettleOutboxRow = trace["intent"]
    claims = trace["claims"]
    parsed_input: async_settle_handler.Input = trace["parsed"]
    assert intent_row.actual_cost_micro == priced_charge, (
        name, intent_row.actual_cost_micro, priced_charge,
    )
    assert intent_row.authorization_id == claims.authorization_id, (
        name, intent_row.authorization_id, claims.authorization_id,
    )
    assert intent_row.workspace_id == claims.workspace_id, (
        name, intent_row.workspace_id, claims.workspace_id,
    )
    assert intent_row.reservation_id == claims.reservation_id, (
        name, intent_row.reservation_id, claims.reservation_id,
    )
    repair = json.loads(intent_row.settle_body)
    assert repair["authorization_id"] == intent_row.authorization_id, (name, repair)
    assert repair["selected_endpoint"] == intent_row.selected_endpoint_id, (name, repair)
    candidate = next(
        c for c in parsed_input.snapshot.candidates
        if c.endpoint_id == intent_row.selected_endpoint_id
    )
    cache_read = int(repair["cache_read_input_tokens"])
    cache_creation = int(repair["cache_creation_input_tokens"])
    actual_input = int(repair["actual_input_tokens"])
    if provider_input_excludes_cache(candidate.provider, intent_row.model_id):
        uncached_input = actual_input
        total_prompt = uncached_input + cache_read + cache_creation
    else:
        total_prompt = actual_input
        uncached_input = total_prompt - cache_read - cache_creation
    return {
        "authorization_id": intent_row.authorization_id,
        "generation_id": generation_id_for_authorization(intent_row.authorization_id),
        "workspace_id": intent_row.workspace_id,
        "key_hash": claims.key_id,
        "reservation_id": intent_row.reservation_id or "",
        "invocation_nonce": claims.invocation_nonce,
        "endpoint": intent_row.selected_endpoint_id,
        "model": intent_row.model_id,
        "provider": candidate.provider,
        "route_type": repair["route_type"],
        "streamed": bool(repair["streamed"]),
        "usage": {
            "uncached_input_tokens": uncached_input,
            "total_prompt_tokens": total_prompt,
            "output_tokens": int(repair["actual_output_tokens"]),
            "cache_read_tokens": cache_read,
            "cache_creation_tokens": cache_creation,
            "reasoning_tokens": int(repair["reasoning_tokens"]),
        },
        "charge": int(intent_row.actual_cost_micro),
        "payload_hash": intent_row.payload_hash,
        "expires": int(claims.exp),
        **_said_of(parsed_input),
    }


def _observed_refusal_stage(
    name: str,
    trace: dict[str, Any],
    status_code: int,
    resp_body: dict[str, Any] | None,
    *,
    cfg: Settings | None = None,
    workspace_id: str | None = None,
) -> str:
    """Derive the stage where Python refused directly from what ran."""
    stage = trace.get("stage")
    if isinstance(stage, str):
        return stage
    if trace.get("enqueued") and trace.get("row_read") and status_code == 202:
        return "unmarked"
    if (
        status_code == 200
        and isinstance(resp_body, dict)
        and isinstance(resp_body.get("data"), dict)
        and isinstance(resp_body["data"].get("acceptance"), dict)
        and resp_body["data"]["acceptance"].get("status") == "sync_required"
    ):
        reason = resp_body["data"].get("reason")
        if not trace.get("row_read"):
            if reason == "ticket_expired":
                return "ticket_expired"
            if reason == "unsupported_cohort":
                return "exclusion" if trace.get("excluded") is not None else "decide_off"
            if reason == "disabled" and cfg is not None and not cfg.async_settle_admission_enabled:
                return "policy_disabled"
        elif (
            reason == "not_eligible"
            and cfg is not None
            and workspace_id is not None
            and not cfg.async_settle_pilot_allows(workspace_id)
        ):
            return "policy_not_taken"
    raise AssertionError(
        f"{name}: could not observe Python refusal stage (status={status_code}, trace={trace})"
    )


def _observed_refusal_rule_owner(
    name: str,
    trace: dict[str, Any],
    stage: str,
) -> str:
    """Derive the first Python check that rejected a refused settle."""
    if stage == "unmarked":
        return "marked_row"
    if stage == "settled":
        return "fastpath_marked.settle"
    if stage == "ticketed_row":
        return "_ticketed_row"
    if stage == "let_in":
        return "_let_in"
    if stage == "intent":
        return "intent"
    if stage == "read_row":
        if not trace.get("hold_marked_raised"):
            return "_authorization_of"
        if "not_as_written" not in trace:
            return "_hold_marked_row"
        if trace.get("not_admitted_so"):
            return "not_admitted_so"
        wrong = trace["not_as_written"]
        if (
            trace.get("let_in_as_written_failed")
            and wrong[:1] == ["candidate_endpoint_ids"]
            and wrong.count("candidate_endpoint_ids") == 1
        ):
            return "_let_in_as_written"
        if (
            trace.get("ended_as_written_failed")
            and wrong[:1] == ["finalization_outcome"]
            and wrong.count("finalization_outcome") == 1
        ):
            return "_ended_as_written"
        return "_not_as_written"
    if stage in READ_STAGE_REASONS or stage in ROW_STAGE_REASONS:
        return stage
    raise AssertionError(f"{name}: cannot derive Python rule owner for stage {stage!r} (trace={trace})")


def _ask_expect(name: str, resp: Any, sent: list[dict[str, Any]]) -> dict[str, Any]:
    assert resp.status_code == 200, (name, resp.status_code, resp.body)
    assert len(sent) == 1, (name, len(sent))
    call = sent[0]
    assert call["path"] == "/v1/settle", (name, call["path"])
    req_body = call["body"]
    full_bytes = base64.b64decode(req_body["Full"])
    money_bytes = base64.b64decode(req_body["Money"])
    return {
        "ask": {
            "frontdoor_body": call["raw"].decode("utf-8"),
            "envelope": req_body["Envelope"],
            "row": req_body["Row"],
            "charge": int(req_body["Charge"]),
            "full": full_bytes.decode("utf-8"),
            "full_sha256": hashlib.sha256(full_bytes).hexdigest(),
            "money": money_bytes.decode("utf-8"),
            "origin": req_body["Origin"],
            "won": bytes(resp.body).decode("utf-8"),
        },
        "refusal": None,
    }


def _refusal_expect(
    name: str,
    trace: dict[str, Any],
    status_code: int,
    resp_body: dict[str, Any] | None,
    *,
    expect_reason: str,
    expect_rule: str,
    cfg: Settings | None = None,
    workspace_id: str | None = None,
    resp_text: str | None = None,
) -> dict[str, Any]:
    observed_stage = _observed_refusal_stage(
        name, trace, status_code, resp_body, cfg=cfg, workspace_id=workspace_id,
    )
    if observed_stage in READ_STAGE_REASONS:
        assert not trace["row_read"], (name, observed_stage, trace)
        assert expect_reason in READ_STAGE_REASONS[observed_stage], (
            name, observed_stage, expect_reason,
        )
    elif observed_stage in ROW_STAGE_REASONS:
        assert trace["row_read"], (name, observed_stage, trace)
        assert expect_reason in ROW_STAGE_REASONS[observed_stage], (
            name, observed_stage, expect_reason,
        )
    else:
        raise AssertionError(f"{name}: unrecognized stage {observed_stage!r}")
    observed_owner = _observed_refusal_rule_owner(name, trace, observed_stage)
    rule_owner, sep, rule_detail = expect_rule.partition(":")
    assert sep == ":" and rule_detail, (name, expect_rule)
    assert rule_owner == observed_owner, (
        f"{name}: expect_rule {expect_rule!r} names {rule_owner!r}, "
        f"but Python failed first in {observed_owner!r} (trace={trace})"
    )
    refusal: dict[str, Any] = {
        "stage": observed_stage,
        "reason": expect_reason,
        "python_rule": f"{observed_owner}:{rule_detail}",
        "status_code": status_code,
    }
    if resp_text is not None:
        refusal["body"] = resp_text
    if observed_stage == "exclusion":
        excluded = trace.get("excluded")
        assert isinstance(excluded, str) and excluded, (name, trace)
        refusal["exclusion"] = excluded
    elif observed_stage == "price":
        has_charge = "evaluated_charge" in trace
        has_error = "evaluate_error" in trace
        assert has_charge != has_error, (name, trace)
        if has_charge:
            refusal["evaluated_charge"] = int(trace["evaluated_charge"])
        else:
            err_word = trace["evaluate_error"]
            assert isinstance(err_word, str) and err_word, (name, trace)
            refusal["evaluate_error"] = err_word
    return {
        "ask": None,
        "refusal": refusal,
    }


def _run_case(
    name: str,
    *,
    db_row: dict[str, Any],
    snapshot: billing.BillingSnapshot,
    ticket_auth: GatewayAuthorization | None = None,
    selected_endpoint: str | None = None,
    raw_usage: dict[str, int] | None = None,
    route_type: str = "chat.completions",
    streamed: bool = True,
    activity: dict[str, Any] | None = None,
    provider_names: dict[str, str] | None = None,
    live_models: dict[str, Model] | None = None,
    live_endpoints: dict[str, ModelEndpoint] | None = None,
    expect_reason: str | None = None,
    expect_rule: str | None = None,
    expect_status: int | None = None,
    cfg: Settings | None = None,
    rt: Runtime | None = None,
    now: int = NOW,
    raw_bytes: bytes | None = None,
    selected_provider: str | None = None,
    provider_display: str | None = None,
    kind: str = "settle",
    synchronous: bool = False,
    record_refusal_body: bool = False,
    classify_refusal: Callable[
        [str, dict[str, Any], int, dict[str, Any] | None, HTTPException | None],
        tuple[str, str],
    ] | None = None,
) -> dict[str, Any]:
    cfg = _settings() if cfg is None else cfg
    rt = _runtime() if rt is None else rt
    if raw_bytes is None:
        assert ticket_auth is not None and selected_endpoint is not None and raw_usage is not None
        raw_bytes = _signed_settle_request(
            ticket_auth=ticket_auth,
            snapshot=snapshot,
            selected_endpoint=selected_endpoint,
            raw_usage=raw_usage,
            route_type=route_type,
            streamed=streamed,
            rt=rt,
            cfg=cfg,
            activity=activity,
        )
        if selected_provider is None:
            selected_provider = next(
                c.provider for c in snapshot.candidates if c.endpoint_id == selected_endpoint
            )
    pnames = {
        PROVIDER_SLUG: PROVIDER_NAME,
        ALT_PROVIDER_SLUG: ALT_PROVIDER_NAME,
        ANTHROPIC_PROVIDER_SLUG: ANTHROPIC_PROVIDER_NAME,
        BEDROCK_PROVIDER_SLUG: BEDROCK_PROVIDER_NAME,
    }
    if provider_names:
        pnames.update(provider_names)
    if provider_display is None:
        assert selected_provider is not None, name
        provider_display = pnames[selected_provider]
    providers = {slug: _provider(slug, display) for slug, display in pnames.items()}
    models = (
        {c.model_id: _model(c.model_id, c.provider) for c in snapshot.candidates}
        if live_models is None
        else live_models
    )
    endpoints = (
        {c.endpoint_id: _endpoint(c.model_id, c.provider) for c in snapshot.candidates}
        if live_endpoints is None
        else live_endpoints
    )

    trace: dict[str, Any] = {"row_read": False, "enqueued": False}
    with _patched_env(
        db_row, cfg, providers=providers, models=models, endpoints=endpoints, trace=trace, now=now,
    ) as (sent, _outbox):
        if expect_reason is None and classify_refusal is None:
            resp = async_settle_handler.handle(
                raw_bytes,
                kind=kind,
                runtime=rt,
                settings=cfg,
                started=0.0,
                synchronous=synchronous,
            )
            expect_obj = _ask_expect(name, resp, sent)
        else:
            status_code: int
            resp_body: dict[str, Any] | None = None
            resp_text: str | None = None
            caught_exc: HTTPException | None = None
            resp_obj: Any = None
            try:
                resp_obj = async_settle_handler.handle(
                    raw_bytes,
                    kind=kind,
                    runtime=rt,
                    settings=cfg,
                    started=0.0,
                    synchronous=synchronous,
                )
                status_code = resp_obj.status_code
                resp_text = bytes(resp_obj.body).decode("utf-8")
                resp_body = json.loads(resp_text)
            except HTTPException as exc:
                caught_exc = exc
                status_code = exc.status_code
                resp_text = json.dumps(exc.detail, separators=(",", ":"))
            if expect_reason is None and caught_exc is None and len(sent) == 1:
                expect_obj = _ask_expect(name, resp_obj, sent)
            else:
                assert len(sent) == 0, (name, "expected no /v1/settle call on refusal", sent)
                if expect_reason is not None:
                    assert expect_status is not None and status_code == expect_status, (
                        name, status_code, expect_status,
                    )
                    assert expect_rule is not None
                    reason, rule = expect_reason, expect_rule
                else:
                    assert classify_refusal is not None
                    reason, rule = classify_refusal(name, trace, status_code, resp_body, caught_exc)
                observed_workspace = (
                    trace["intent"].workspace_id
                    if "intent" in trace
                    else trace["claims"].workspace_id
                    if "claims" in trace
                    else None
                )
                expect_obj = _refusal_expect(
                    name,
                    trace,
                    status_code,
                    resp_body,
                    expect_reason=reason,
                    expect_rule=rule,
                    cfg=cfg,
                    workspace_id=observed_workspace,
                    resp_text=resp_text if record_refusal_body else None,
                )

    observed_settle: dict[str, Any] | None
    if expect_obj["ask"] is not None:
        observed_settle = _observed_settle(name, trace)
    else:
        refusal_stage = expect_obj["refusal"]["stage"]
        if refusal_stage in NO_INTENT_REFUSAL_STAGES:
            assert "intent" not in trace, (name, refusal_stage, trace)
            if refusal_stage == "intent":
                assert "priced_charge" in trace, (name, refusal_stage, trace)
            else:
                assert "priced_charge" not in trace, (name, refusal_stage, trace)
            observed_settle = None
        else:
            observed_settle = _observed_settle(name, trace)

    return {
        "name": name,
        "body": raw_bytes.decode("utf-8"),
        "rules": {
            "keys": [
                {
                    "kid": key.kid,
                    "public_key": key.public_key_b64url,
                    "issuer": key.iss,
                    "audience": key.aud,
                }
                for key in rt.ticket_keys
            ],
            "journal_region": rt.effective_journal_region,
            "epoch": rt.epoch,
            "decide": cfg.async_settle_decide_route,
        },
        "now": now,
        "row": _export_row(db_row),
        "settle": observed_settle,
        "provider_name": provider_display,
        "expect": expect_obj,
    }


def _good_cases() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    std_usage = {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "reasoning_tokens": 0,
    }
    base_snap = _billing_snapshot([BASE_ENDPOINT])

    # 1. Minimal chat stream: all optional authorize members absent, no microseconds.
    a1 = _auth("gwa-edge-chat-stream-min")
    out.append(
        _run_case(
            "chat_stream_minimal",
            db_row=_db_row_from_auth(a1),
            ticket_auth=a1,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 2. Responses stream with every optional authorize member present and microseconds on times.
    a2 = _auth(
        "gwa-edge-resp-all-opt",
        created_at="2026-10-14T12:00:00.123456Z",
        fastpath_end_of_life="2026-10-14T14:00:00.050000Z",
        requested_model_id=MODEL_ID,
        region="us-central1",
        tags={"env": "staging", "tier": "gold"},
        app_id="app-edge-1",
        app_owner_user_id="owner-app-1",
        custom_model_owner_user_id="owner-cm-1",
        gateway_request_id="rlog_0123456789abcdef0123456789abcdef",
        expires_at="2026-10-14T15:00:00Z",
        key_reserved_microdollars=0,
        rampart_fee_basis_points=0,
        custom_model_revision=2,
        user_provided_model_revision=3,
        user_model_prompt_price_microdollars_per_m=100,
        user_model_completion_price_microdollars_per_m=200,
        user_model_owner_user_id="owner-upm-1",
    )
    out.append(
        _run_case(
            "responses_stream_all_optionals",
            db_row=_db_row_from_auth(a2),
            ticket_auth=a2,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="responses",
            streamed=True,
        )
    )

    # 3. Decide route (non-streamed).
    a3 = _auth("gwa-edge-decide", region="us-east1", requested_model_id=MODEL_ID)
    out.append(
        _run_case(
            "decide_non_stream",
            db_row=_db_row_from_auth(a3),
            ticket_auth=a3,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="decide",
            streamed=False,
        )
    )

    # 4. Non-streamed chat.
    a4 = _auth("gwa-edge-chat-nonstream", region="us-central1")
    out.append(
        _run_case(
            "chat_non_stream",
            db_row=_db_row_from_auth(a4),
            ticket_auth=a4,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=False,
        )
    )

    # 5. Non-streamed responses.
    a5 = _auth("gwa-edge-resp-nonstream", region="us-central1")
    out.append(
        _run_case(
            "responses_non_stream",
            db_row=_db_row_from_auth(a5),
            ticket_auth=a5,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="responses",
            streamed=False,
        )
    )

    # 6. Row with heartbeats and multiple candidates (including a model with @),
    # selecting the second candidate.
    multi_eps = [BASE_ENDPOINT, ALT_ENDPOINT, THIRD_ENDPOINT]
    a6 = _auth(
        "gwa-edge-hb-multi",
        endpoints=multi_eps,
        region="us-central1",
        requested_model_id=MODEL_ID,
    )
    beats6 = {
        "started_at": dt.datetime(2026, 10, 14, 12, 0, 0, 250_000, tzinfo=dt.UTC),
        "heartbeat_seq": 3,
        "heartbeat_at": dt.datetime(2026, 10, 14, 12, 0, 2, tzinfo=dt.UTC),
        "heartbeat_hash": "ab" * 32,
        "selected_endpoint_id": ALT_ENDPOINT_ID,
        "delivered_usage": (
            '{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,'
            '"input_tokens":40,"output_tokens":20,"price_tier_input_tokens":0,"reasoning_tokens":0}'
        ),
    }
    out.append(
        _run_case(
            "with_heartbeats_and_multi_candidates",
            db_row=_db_row_from_auth(a6, beats=beats6),
            ticket_auth=a6,
            snapshot=_billing_snapshot(multi_eps),
            selected_endpoint=ALT_ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 7. Without heartbeats and NULL heartbeat_seq column (payload still holds 0).
    a7 = _auth("gwa-edge-no-hb-null-seq", region="us-central1")
    out.append(
        _run_case(
            "without_heartbeats_null_seq",
            db_row=_db_row_from_auth(a7, col_overrides={"heartbeat_seq": None}),
            ticket_auth=a7,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 8. Cache-exclusive provider (anthropic) with every usage member nonzero.
    a8 = _auth(
        "gwa-edge-anthropic-usage",
        endpoints=[ANTHROPIC_ENDPOINT],
        region="us-central1",
        requested_model_id=ANTHROPIC_MODEL_ID,
    )
    out.append(
        _run_case(
            "cache_exclusive_anthropic_all_usage",
            db_row=_db_row_from_auth(a8),
            ticket_auth=a8,
            snapshot=_billing_snapshot([ANTHROPIC_ENDPOINT]),
            selected_endpoint=ANTHROPIC_ENDPOINT_ID,
            raw_usage={
                "input_tokens": 120,
                "output_tokens": 80,
                "cache_read_tokens": 40,
                "cache_creation_tokens": 15,
                "reasoning_tokens": 25,
            },
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 9. Cache-exclusive reseller (amazon-bedrock serving anthropic/ model) with all usage nonzero.
    a9 = _auth(
        "gwa-edge-bedrock-claude",
        endpoints=[BEDROCK_ENDPOINT],
        region="us-central1",
        requested_model_id=BEDROCK_MODEL_ID,
    )
    out.append(
        _run_case(
            "cache_exclusive_bedrock_claude_all_usage",
            db_row=_db_row_from_auth(a9),
            ticket_auth=a9,
            snapshot=_billing_snapshot([BEDROCK_ENDPOINT]),
            selected_endpoint=BEDROCK_ENDPOINT_ID,
            raw_usage={
                "input_tokens": 50,
                "output_tokens": 60,
                "cache_read_tokens": 30,
                "cache_creation_tokens": 10,
                "reasoning_tokens": 20,
            },
            route_type="responses",
            streamed=True,
        )
    )

    # 10. Cache-inclusive provider with every usage member nonzero.
    a10 = _auth("gwa-edge-inclusive-usage", region="us-central1")
    out.append(
        _run_case(
            "cache_inclusive_all_usage_nonzero",
            db_row=_db_row_from_auth(a10),
            ticket_auth=a10,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage={
                "input_tokens": 150,
                "output_tokens": 60,
                "cache_read_tokens": 40,
                "cache_creation_tokens": 10,
                "reasoning_tokens": 25,
            },
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 11. Every usage member zero, charge zero.
    a11 = _auth("gwa-edge-zero-all", region="us-central1")
    out.append(
        _run_case(
            "all_usage_zero_charge_zero",
            db_row=_db_row_from_auth(a11),
            ticket_auth=a11,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage={
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "reasoning_tokens": 0,
            },
            route_type="chat.completions",
            streamed=False,
        )
    )

    # 12. Nonzero usage with zero rates, so charge is zero.
    a12 = _auth("gwa-edge-free-zero-charge", endpoints=[FREE_ENDPOINT], region="us-central1")
    out.append(
        _run_case(
            "nonzero_usage_zero_charge",
            db_row=_db_row_from_auth(a12),
            ticket_auth=a12,
            snapshot=_billing_snapshot([FREE_ENDPOINT]),
            selected_endpoint=FREE_ENDPOINT.id,
            raw_usage={
                "input_tokens": 200,
                "output_tokens": 40,
                "cache_read_tokens": 50,
                "cache_creation_tokens": 10,
                "reasoning_tokens": 10,
            },
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 13. Only uncached input nonzero; output, cache, and reasoning zero.
    a13 = _auth("gwa-edge-input-only", region="us-central1")
    out.append(
        _run_case(
            "only_input_nonzero_others_zero",
            db_row=_db_row_from_auth(a13),
            ticket_auth=a13,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage={
                "input_tokens": 50,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "reasoning_tokens": 0,
            },
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 14. Uncached input zero, cache_read and output nonzero, cache_creation and reasoning zero.
    a14 = _auth("gwa-edge-cache-read-only", region="us-central1")
    out.append(
        _run_case(
            "only_cache_read_and_output_nonzero",
            db_row=_db_row_from_auth(a14),
            ticket_auth=a14,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage={
                "input_tokens": 100,
                "output_tokens": 40,
                "cache_read_tokens": 100,
                "cache_creation_tokens": 0,
                "reasoning_tokens": 0,
            },
            route_type="responses",
            streamed=True,
        )
    )

    # 15. Uncached input and cache_read zero, cache_creation nonzero, reasoning equals output.
    a15 = _auth("gwa-edge-cache-create-reason", region="us-central1")
    out.append(
        _run_case(
            "only_cache_creation_and_reasoning_eq_output",
            db_row=_db_row_from_auth(a15),
            ticket_auth=a15,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage={
                "input_tokens": 60,
                "output_tokens": 30,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 60,
                "reasoning_tokens": 30,
            },
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 16. Quotes, backslashes, control chars, HTML chars, and non-BMP characters.
    tricky = 'quote"slash\\ctrl\x00\x01\x08\x0c\n\r\t\x1f<>&/Z\u00fcrich \u6771\u4eac \U0001f680\U0001d11e'
    a16 = _auth(
        "gwa-edge-unicode-ctrl",
        requested_model_id='req"model\\\n\U0001f680',
        region='reg"1\t\U0001d11e',
        app_id=tricky,
        app_owner_user_id='owner"\x00\u6771',
        tags={
            'k"1\\\n\x1f\U0001f680': tricky,
            "plain": "value",
        },
    )
    out.append(
        _run_case(
            "texts_quotes_controls_non_bmp",
            db_row=_db_row_from_auth(a16),
            ticket_auth=a16,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
            provider_names={PROVIDER_SLUG: 'Prov "Name" \\\t\n\x1f <Caf\u00e9 \U0001f680\U0001d11e>'},
        )
    )

    # 17. Present empty string region (kept in auth finalized_region and benchmark).
    a17 = _auth("gwa-edge-empty-region", region="")
    out.append(
        _run_case(
            "region_empty_string",
            db_row=_db_row_from_auth(a17),
            ticket_auth=a17,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 18. End of life with positive non-UTC offset and no microseconds.
    a18 = _auth(
        "gwa-edge-eol-offset",
        fastpath_end_of_life="2026-10-14T16:00:00+02:00",
        region="eu-west1",
    )
    out.append(
        _run_case(
            "end_of_life_offset_no_micros",
            db_row=_db_row_from_auth(a18),
            ticket_auth=a18,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 19. End of life with negative non-UTC offset and microseconds, created_at with trailing-zero micros.
    a19 = _auth(
        "gwa-edge-eol-offset-us",
        created_at="2026-10-14T12:00:00.500000Z",
        fastpath_end_of_life="2026-10-14T09:00:00.050000-05:00",
        region="us-east1",
    )
    out.append(
        _run_case(
            "end_of_life_offset_with_micros",
            db_row=_db_row_from_auth(a19),
            ticket_auth=a19,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 20. Authorization ID with URL-reserved chars to exercise quote(sid, safe="").
    a20 = _auth(
        "gwa-edge:quote@a+b/c_d.e-f",
        invocation_nonce="nonce-quote-case",
        region="us-central1",
    )
    out.append(
        _run_case(
            "auth_id_url_quote_chars",
            db_row=_db_row_from_auth(a20),
            ticket_auth=a20,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 21. Synthetic monitoring tag does not mark Generation.synthetic true on async-v1.
    a21 = _auth(
        "gwa-edge-synth-tag",
        tags={"purpose": "synthetic_monitoring"},
        region="us-central1",
    )
    out.append(
        _run_case(
            "synthetic_monitoring_tag",
            db_row=_db_row_from_auth(a21),
            ticket_auth=a21,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 22. Tiered pricing snapshot and max int64 stage_d token limits.
    a22 = _auth(
        "gwa-edge-tiered-max64",
        endpoints=[BASE_ENDPOINT],
        tiered=True,
        estimated_microdollars=10_000_000,
        stage_d_prompt_tokens=2**63 - 1,
        stage_d_max_output_tokens=2**63 - 1,
        region="us-central1",
    )
    out.append(
        _run_case(
            "tiered_pricing_and_max_int64",
            db_row=_db_row_from_auth(a22),
            ticket_auth=a22,
            snapshot=_billing_snapshot([BASE_ENDPOINT], tiered=True),
            selected_endpoint=BASE_ENDPOINT.id,
            raw_usage={
                "input_tokens": 250,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "reasoning_tokens": 0,
            },
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 23. End of life at the largest UTC offsets Python accepts (+23:59 and -23:59).
    a23 = _auth(
        "gwa-edge-eol-plus-2359",
        fastpath_end_of_life="2026-10-15T13:59:00+23:59",
        region="us-central1",
    )
    out.append(
        _run_case(
            "end_of_life_offset_plus_2359",
            db_row=_db_row_from_auth(a23),
            ticket_auth=a23,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    a24 = _auth(
        "gwa-edge-eol-minus-2359",
        fastpath_end_of_life="2026-10-13T14:01:00-23:59",
        region="us-central1",
    )
    out.append(
        _run_case(
            "end_of_life_offset_minus_2359",
            db_row=_db_row_from_auth(a24),
            ticket_auth=a24,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 25. Optional raw_usage counters left out alone and all three together.
    for suffix, raw in (
        (
            "cache_read",
            {"input_tokens": 100, "output_tokens": 50, "cache_creation_tokens": 10, "reasoning_tokens": 15},
        ),
        (
            "cache_creation",
            {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 20, "reasoning_tokens": 15},
        ),
        (
            "reasoning",
            {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 20, "cache_creation_tokens": 10},
        ),
        (
            "all_optional",
            {"input_tokens": 100, "output_tokens": 50},
        ),
    ):
        auth_opt = _auth(f"gwa-edge-omit-{suffix}", region="us-central1")
        out.append(
            _run_case(
                f"raw_usage_omit_{suffix}",
                db_row=_db_row_from_auth(auth_opt),
                ticket_auth=auth_opt,
                snapshot=base_snap,
                selected_endpoint=ENDPOINT_ID,
                raw_usage=raw,
                route_type="chat.completions",
                streamed=True,
            )
        )

    # 26. Charge below, equal to, and over the authorization's hold (1,000 microdollars).
    for case_name, auth_suffix, inp in (
        ("charge_below_hold", "below-hold", 999),
        ("charge_at_hold", "at-hold", 1_000),
        ("charge_over_hold", "over-hold", 1_001),
    ):
        auth_hold = _auth(f"gwa-edge-{auth_suffix}", estimated_microdollars=1_000, region="us-central1")
        out.append(
            _run_case(
                case_name,
                db_row=_db_row_from_auth(auth_hold),
                ticket_auth=auth_hold,
                snapshot=base_snap,
                selected_endpoint=ENDPOINT_ID,
                raw_usage={"input_tokens": inp, "output_tokens": 0},
                route_type="chat.completions",
                streamed=True,
            )
        )

    # 27. Size class 2^63-1 in the settle itself, including free input and
    # cache_read both at 2^63-1 with the other optional counters left out.
    a_max_cr = _auth("gwa-edge-max64-cache-read", endpoints=[FREE_ENDPOINT], region="us-central1")
    out.append(
        _run_case(
            "int64_max_free_input_and_cache_read_omit_rest",
            db_row=_db_row_from_auth(a_max_cr),
            ticket_auth=a_max_cr,
            snapshot=_billing_snapshot([FREE_ENDPOINT]),
            selected_endpoint=FREE_ENDPOINT.id,
            raw_usage={"input_tokens": MAX_INT, "output_tokens": 0, "cache_read_tokens": MAX_INT},
            route_type="chat.completions",
            streamed=True,
        )
    )

    a_max_cc = _auth("gwa-edge-max64-cache-create", endpoints=[FREE_ENDPOINT], region="us-central1")
    out.append(
        _run_case(
            "int64_max_free_cache_creation_and_output_omit_read",
            db_row=_db_row_from_auth(a_max_cc),
            ticket_auth=a_max_cc,
            snapshot=_billing_snapshot([FREE_ENDPOINT]),
            selected_endpoint=FREE_ENDPOINT.id,
            raw_usage={
                "input_tokens": MAX_INT,
                "output_tokens": MAX_INT,
                "cache_creation_tokens": MAX_INT,
                "reasoning_tokens": MAX_INT,
            },
            route_type="chat.completions",
            streamed=True,
        )
    )

    a_max_ex = _auth("gwa-edge-max64-excludes-sum", endpoints=[FREE_ANTHROPIC_ENDPOINT], region="us-central1")
    out.append(
        _run_case(
            "int64_max_excludes_cache_sum",
            db_row=_db_row_from_auth(a_max_ex),
            ticket_auth=a_max_ex,
            snapshot=_billing_snapshot([FREE_ANTHROPIC_ENDPOINT]),
            selected_endpoint=FREE_ANTHROPIC_ENDPOINT.id,
            raw_usage={"input_tokens": MAX_INT - 1, "output_tokens": 0, "cache_read_tokens": 1},
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 28. Size class one across counts and minimum charge of one microdollar.
    a_min_one = _auth("gwa-edge-charge-min-one", endpoints=[MIN_CHARGE_ENDPOINT], region="us-central1")
    out.append(
        _run_case(
            "charge_minimum_one",
            db_row=_db_row_from_auth(a_min_one),
            ticket_auth=a_min_one,
            snapshot=_billing_snapshot([MIN_CHARGE_ENDPOINT]),
            selected_endpoint=MIN_CHARGE_ENDPOINT.id,
            raw_usage={"input_tokens": 1, "output_tokens": 0},
            route_type="chat.completions",
            streamed=True,
        )
    )

    a_one_ex = _auth("gwa-edge-counts-one-ex", endpoints=[ANTHROPIC_ENDPOINT], region="us-central1")
    out.append(
        _run_case(
            "counts_size_one_excludes_cache",
            db_row=_db_row_from_auth(a_one_ex),
            ticket_auth=a_one_ex,
            snapshot=_billing_snapshot([ANTHROPIC_ENDPOINT]),
            selected_endpoint=ANTHROPIC_ENDPOINT_ID,
            raw_usage={
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_read_tokens": 1,
                "cache_creation_tokens": 1,
                "reasoning_tokens": 1,
            },
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 29. Tier boundary at 100 and one either side (99, 100, 101).
    tiered_snap = _billing_snapshot([BASE_ENDPOINT], tiered=True)
    for case_name, auth_suffix, prompt_tokens in (
        ("tier_below_boundary", "tier-99", 99),
        ("tier_at_boundary", "tier-100", 100),
        ("tier_above_boundary", "tier-101", 101),
    ):
        a_tier = _auth(
            f"gwa-edge-{auth_suffix}",
            endpoints=[BASE_ENDPOINT],
            tiered=True,
            region="us-central1",
        )
        out.append(
            _run_case(
                case_name,
                db_row=_db_row_from_auth(a_tier),
                ticket_auth=a_tier,
                snapshot=tiered_snap,
                selected_endpoint=BASE_ENDPOINT.id,
                raw_usage={"input_tokens": prompt_tokens, "output_tokens": 0},
                route_type="chat.completions",
                streamed=True,
            )
        )

    # 30. Full crossing of prompt parts (uncached, cache_read, cache_creation)
    # and prompt convention.
    for conv_name, ep in (("includes", BASE_ENDPOINT), ("excludes", ANTHROPIC_ENDPOINT)):
        ep_snap = _billing_snapshot([ep])
        for u_flag, r_flag, c_flag in itertools.product((0, 1), repeat=3):
            uncached = 30 if u_flag else 0
            cache_read = 60 if r_flag else 0
            cache_create = 10 if c_flag else 0
            inp = uncached + cache_read + cache_create if conv_name == "includes" else uncached
            a_pp = _auth(
                f"gwa-edge-parts-{conv_name}-u{u_flag}-r{r_flag}-c{c_flag}",
                endpoints=[ep],
                region="us-central1",
            )
            out.append(
                _run_case(
                    f"prompt_parts_{conv_name}_u{u_flag}_r{r_flag}_c{c_flag}",
                    db_row=_db_row_from_auth(a_pp),
                    ticket_auth=a_pp,
                    snapshot=ep_snap,
                    selected_endpoint=ep.id,
                    raw_usage={
                        "input_tokens": inp,
                        "output_tokens": 20,
                        "cache_read_tokens": cache_read,
                        "cache_creation_tokens": cache_create,
                        "reasoning_tokens": 0,
                    },
                    route_type="chat.completions",
                    streamed=True,
                )
            )

    # 31. Endpoint repriced or retired in the live catalog between authorize and settle.
    a_repriced = _auth("gwa-edge-repriced", region="us-central1")
    repriced_live = _endpoint(MODEL_ID, PROVIDER_SLUG, prompt_rate=9_000_000, completion_rate=18_000_000)
    out.append(
        _run_case(
            "endpoint_repriced_in_live_catalog",
            db_row=_db_row_from_auth(a_repriced),
            ticket_auth=a_repriced,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
            live_endpoints={ENDPOINT_ID: repriced_live},
        )
    )

    a_retired = _auth("gwa-edge-retired", region="us-central1")
    out.append(
        _run_case(
            "endpoint_retired_from_live_catalog",
            db_row=_db_row_from_auth(a_retired),
            ticket_auth=a_retired,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
            live_models={},
            live_endpoints={},
        )
    )

    # 32. Exact accepted boundaries beside row and intent refusal cases:
    # stage_d_prompt_tokens=0, stage_d_max_output_tokens=1, and 128-char endpoint.
    a_sd_min = _auth(
        "gwa-edge-sd-min-bounds",
        stage_d_prompt_tokens=0,
        stage_d_max_output_tokens=1,
        region="us-central1",
    )
    out.append(
        _run_case(
            "stage_d_prompt_zero_output_one",
            db_row=_db_row_from_auth(a_sd_min),
            ticket_auth=a_sd_min,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    ep_128_model = "fixture-lab/" + "m" * 91
    ep_128 = _endpoint(ep_128_model, PROVIDER_SLUG)
    assert len(ep_128.id) == 128 and len(ep_128.model_id) <= 128
    a_ep128 = _auth("gwa-edge-ep-128", endpoints=[ep_128], region="us-central1")
    out.append(
        _run_case(
            "endpoint_at_128_chars",
            db_row=_db_row_from_auth(a_ep128),
            ticket_auth=a_ep128,
            snapshot=_billing_snapshot([ep_128]),
            selected_endpoint=ep_128.id,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=True,
        )
    )

    # 33. Leased non-streaming row with frozen prices and lease_mark="settle".
    a_not_streaming = _auth(
        "gwa-edge-leased-not-streaming",
        stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON,
        lease_mark="settle",
        region="us-central1",
        requested_model_id=MODEL_ID,
    )
    out.append(
        _run_case(
            "leased_not_streaming_chat",
            db_row=_db_row_from_auth(a_not_streaming),
            ticket_auth=a_not_streaming,
            snapshot=base_snap,
            selected_endpoint=ENDPOINT_ID,
            raw_usage=std_usage,
            route_type="chat.completions",
            streamed=False,
        )
    )

    # 34-37. Leased messages rows (stream and non-stream, includes_cache and
    # excludes_cache with cached tokens) with frozen prices and lease_mark="settle".
    for case_name, auth_id, eps, ep_id, req_model, raw_usage, streamed in (
        (
            "leased_messages_stream_includes_cache",
            "gwa-edge-leased-messages-stream-inc",
            [BASE_ENDPOINT],
            ENDPOINT_ID,
            MODEL_ID,
            {
                "input_tokens": 150,
                "output_tokens": 60,
                "cache_read_tokens": 40,
                "cache_creation_tokens": 10,
                "reasoning_tokens": 25,
            },
            True,
        ),
        (
            "leased_messages_non_stream_includes_cache",
            "gwa-edge-leased-messages-plain-inc",
            [BASE_ENDPOINT],
            ENDPOINT_ID,
            MODEL_ID,
            {
                "input_tokens": 150,
                "output_tokens": 60,
                "cache_read_tokens": 40,
                "cache_creation_tokens": 10,
                "reasoning_tokens": 25,
            },
            False,
        ),
        (
            "leased_messages_stream_excludes_cache",
            "gwa-edge-leased-messages-stream-exc",
            [ANTHROPIC_ENDPOINT],
            ANTHROPIC_ENDPOINT_ID,
            ANTHROPIC_MODEL_ID,
            {
                "input_tokens": 120,
                "output_tokens": 80,
                "cache_read_tokens": 40,
                "cache_creation_tokens": 15,
                "reasoning_tokens": 25,
            },
            True,
        ),
        (
            "leased_messages_non_stream_excludes_cache",
            "gwa-edge-leased-messages-plain-exc",
            [ANTHROPIC_ENDPOINT],
            ANTHROPIC_ENDPOINT_ID,
            ANTHROPIC_MODEL_ID,
            {
                "input_tokens": 120,
                "output_tokens": 80,
                "cache_read_tokens": 40,
                "cache_creation_tokens": 15,
                "reasoning_tokens": 25,
            },
            False,
        ),
    ):
        a_msg = _auth(
            auth_id,
            endpoints=eps,
            stage_d_reason=MESSAGES_SNAPSHOT_REASON,
            lease_mark="settle",
            region="us-central1",
            requested_model_id=req_model,
        )
        out.append(
            _run_case(
                case_name,
                db_row=_db_row_from_auth(a_msg),
                ticket_auth=a_msg,
                snapshot=_billing_snapshot(eps),
                selected_endpoint=ep_id,
                raw_usage=raw_usage,
                route_type="messages",
                streamed=streamed,
            )
        )

    return out


def _activity_cases() -> list[dict[str, Any]]:
    """Settles that say of their request what docs/design/async-settle-activity.md
    lists, and the rows that both make of it."""
    least = {"v": 1, "app": "Example App", "finish_reason": "length", "elapsed_ms": 1_234}
    client = {
        "v": 1, "source": "stainless", "sdk": "openai-python", "sdk_version": "1.99.0", "lang": "python",
        "runtime": "cpython/3.12.1", "os": "macos", "arch": "arm64", "timeout_ms": 60_000, "attempt": 2,
        "prev_outcome": "http_error", "prev_error_class": "read_timeout", "prev_host": "apex",
        "prev_elapsed_ms": 900, "since_first_ms": 1_500, "stream": True, "failover_used": True,
    }
    whole = {
        **least, "finish_reason": "tool_calls", "first_token_ms": 321, "synthetic": False, "user": "user-7",
        "session_id": "session-7", "http_referer": "https://app.example/chat?a=1&b=2",
        "app_categories": ["cli-agent", "chat"], "gateway_request_id": "rlog_0123456789abcdef0123456789abcdef",
        "client": client,
    }
    lowest = {
        **least, "elapsed_ms": 1, "first_token_ms": 1, "user": "", "session_id": "", "http_referer": "http://a",
        "app_categories": [],
        "client": {"attempt": 0, "prev_elapsed_ms": 0, "since_first_ms": 0, "timeout_ms": 1, "stream": False, "failover_used": False},
    }
    highest = {
        **least, "app": "\U0001f600\u00e9\n\"\\" * 24, "finish_reason": "~" * 64, "elapsed_ms": 86_400_000,
        "first_token_ms": 86_400_000, "user": "\U0001f600" * 256, "session_id": "s" + "\u2028" * 254 + "s",
        "http_referer": "https://app.example/" + "~" * 2_028, "app_categories": ["a" * 30, "b" * 30],
    }
    ends_at_midnight = "2026-10-14T23:59:59.999500Z"
    snapshot = _billing_snapshot([BASE_ENDPOINT])
    usage = {"input_tokens": 100, "output_tokens": 50}
    out: list[dict[str, Any]] = []
    for name, activity, asked, changes in (
        ("least", least, {}, {}),
        ("whole", whole, {}, {}),
        ("lowest", lowest, {}, {}),
        ("highest", highest, {}, {}),
        ("nothing_written", whole, {"raw_usage": {"input_tokens": 100, "output_tokens": 0}}, {}),
        ("past_midnight", {**whole, "elapsed_ms": 1_001}, {}, {"created_at": ends_at_midnight}),
        # Past the last time that Python holds the row keeps its own.
        ("past_all_time", {**least, "elapsed_ms": 86_400_000}, {}, {"created_at": "9999-12-31T12:00:00Z"}),
        ("not_streaming", whole, {"streamed": False}, {}),
        ("responses", {**least, "finish_reason": "stop"}, {"route_type": "responses"}, {}),
        # The authorization keeps its own request id, and the settle's rows have the settle's.
        ("other_request_id", whole, {}, {"gateway_request_id": "rlog_fedcba9876543210fedcba9876543210"}),
    ):
        auth = _auth("gwa-edge-activity-" + name.replace("_", "-"), **changes)
        out.append(_run_case(
            f"activity_{name}", db_row=_db_row_from_auth(auth), ticket_auth=auth, snapshot=snapshot,
            selected_endpoint=ENDPOINT_ID, activity=activity, **{"raw_usage": usage, **asked},
        ))
    # A speed whose decimal text needs an exponent.
    fastest = _auth("gwa-edge-activity-fastest", endpoints=[FREE_ENDPOINT])
    out.append(_run_case(
        "activity_fastest", db_row=_db_row_from_auth(fastest), ticket_auth=fastest,
        snapshot=_billing_snapshot([FREE_ENDPOINT]), selected_endpoint=FREE_ENDPOINT.id,
        activity={**least, "elapsed_ms": 1}, raw_usage={"input_tokens": 0, "output_tokens": 2**63 - 1},
    ))
    return out


def _refused_cases() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    std_usage = {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "reasoning_tokens": 0,
    }
    base_snap = _billing_snapshot([BASE_ENDPOINT])
    base = _auth(
        "gwa-edge-refuse-base",
        region="us-central1",
        requested_model_id=MODEL_ID,
        gateway_request_id="rlog_0123456789abcdef0123456789abcdef",
    )
    good_payload = _authorization_payload_json(base)
    good_obj = json.loads(good_payload)

    def refuse(
        name: str,
        *,
        db_row: dict[str, Any],
        reason: str,
        rule: str,
        status: int,
        ticket_auth: GatewayAuthorization = base,
        snapshot: billing.BillingSnapshot = base_snap,
        selected_endpoint: str = ENDPOINT_ID,
        provider_names: dict[str, str] | None = None,
    ) -> None:
        out.append(
            _run_case(
                name,
                db_row=db_row,
                ticket_auth=ticket_auth,
                snapshot=snapshot,
                selected_endpoint=selected_endpoint,
                raw_usage=std_usage,
                route_type="chat.completions",
                streamed=True,
                provider_names=provider_names,
                expect_reason=reason,
                expect_rule=rule,
                expect_status=status,
            )
        )

    def mut_payload(
        changes: dict[str, Any],
        *,
        drop: tuple[str, ...] = (),
        base_obj: dict[str, Any] = good_obj,
    ) -> str:
        original = json_body(base_obj)
        obj = copy.deepcopy(base_obj)
        for k in drop:
            if k not in obj:
                raise AssertionError(f"drop key {k!r} not present in payload")
            del obj[k]
        for k, v in changes.items():
            if k in obj and type(obj[k]) is type(v) and obj[k] == v:
                raise AssertionError(f"payload member {k!r} did not change (still {v!r})")
            obj[k] = v
        out_text = json_body(obj)
        if out_text == original:
            raise AssertionError("mut_payload produced unchanged payload text")
        return out_text

    def raw_payload_member(key: str, raw_json_value: str, *, base_obj: dict[str, Any] = good_obj) -> str:
        sentinel = "__TR_EDGE_PAYLOAD_SENTINEL__"
        original = json_body(base_obj)
        if key not in base_obj:
            raise AssertionError(f"payload member {key!r} does not exist")
        if sentinel in original:
            raise AssertionError("sentinel unexpectedly present in base payload")
        marked = copy.deepcopy(base_obj)
        marked[key] = sentinel
        encoded = json_body(marked)
        quoted = json.dumps(sentinel)
        if encoded.count(quoted) != 1:
            raise AssertionError(f"expected sentinel once for {key!r}, got {encoded.count(quoted)}")
        idx = encoded.index(quoted)
        result = encoded[:idx] + raw_json_value + encoded[idx + len(quoted):]
        if result == original:
            raise AssertionError(f"raw payload mutation for {key!r} did not change text")
        return result

    def dup_payload_member(key: str, dup_value: Any, *, base_obj: dict[str, Any] = good_obj) -> str:
        if key not in base_obj:
            raise AssertionError(f"payload member {key!r} does not exist")
        first_raw = json.dumps(base_obj[key], sort_keys=True, separators=(",", ":"))
        second_raw = json.dumps(dup_value, sort_keys=True, separators=(",", ":"))
        pair_raw = first_raw + "," + json.dumps(key) + ":" + second_raw
        return raw_payload_member(key, pair_raw, base_obj=base_obj)

    def row_with(
        *,
        payload: str | None = good_payload,
        cols: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return _db_row_from_auth(base, payload_override=payload, col_overrides=cols)

    # -- 1. Not marked --
    unmarked = dataclasses.replace(base, lease_mark=None)
    refuse(
        "refuse_unmarked_row",
        db_row=_db_row_from_auth(unmarked),
        reason="not_marked",
        rule="marked_row:unmarked_enqueued",
        status=202,
    )

    # -- 2. Settled --
    settled_ok = copy.deepcopy(base)
    settled_ok.record_finalization(
        success=True,
        actual_microdollars=200,
        selected_usage_type=UsageType.CREDITS,
        generation=SimpleNamespace(
            id=generation_id_for_authorization(base.id),
            model=MODEL_ID,
            provider=PROVIDER_SLUG,
            region=base.region,
            tokens_prompt=100,
            tokens_completion=50,
            reasoning_tokens=0,
            cached_input_tokens=0,
            gateway_request_id=None,
        ),
    )
    refuse(
        "refuse_settled_normal",
        db_row=_db_row_from_auth(settled_ok),
        reason="settled",
        rule="fastpath_marked.settle:already_settled",
        status=409,
    )

    settled_ref = copy.deepcopy(base)
    settled_ref.record_finalization(
        success=False,
        actual_microdollars=0,
        selected_usage_type=UsageType.CREDITS,
        generation=None,
        outcome="refunded",
    )
    refuse(
        "refuse_settled_refunded",
        db_row=_db_row_from_auth(settled_ref),
        reason="settled",
        rule="fastpath_marked.settle:already_settled_refunded",
        status=409,
    )

    settled_zr = copy.deepcopy(base)
    settled_zr.record_finalization(
        success=False,
        actual_microdollars=0,
        selected_usage_type=UsageType.CREDITS,
        generation=None,
        outcome="refunded",
    )
    refuse(
        "refuse_settled_zero_reap",
        db_row=_db_row_from_auth(
            settled_zr,
            zero_reap_at_dt=dt.datetime(2026, 10, 14, 12, 5, 0, tzinfo=dt.UTC),
        ),
        reason="settled",
        rule="fastpath_marked.settle:already_settled_zero_reap",
        status=409,
    )

    # -- 3. Not as written (AuthorizationDataError -> 503) --
    refuse(
        "refuse_lease_mark_col_null_payload_set",
        db_row=row_with(cols={"lease_mark": None}),
        reason="not_as_written",
        rule="_authorization_of:lease_mark_disagrees",
        status=503,
    )
    refuse(
        "refuse_lease_mark_col_set_payload_absent",
        db_row=row_with(payload=mut_payload({}, drop=("lease_mark",))),
        reason="not_as_written",
        rule="_not_as_written:lease_mark",
        status=503,
    )
    refuse(
        "refuse_lease_mark_col_set_payload_other",
        db_row=row_with(payload=mut_payload({"lease_mark": "other"})),
        reason="not_as_written",
        rule="_not_as_written:lease_mark",
        status=503,
    )

    # Payload JSON and canonicalization checks.
    refuse(
        "refuse_payload_null",
        db_row={**_db_row_from_auth(base), "payload": None},
        reason="not_as_written",
        rule="_hold_marked_row:payload_null",
        status=503,
    )
    refuse(
        "refuse_payload_invalid_json",
        db_row=row_with(payload="{"),
        reason="not_as_written",
        rule="_hold_marked_row:payload_json",
        status=503,
    )
    refuse(
        "refuse_payload_not_object",
        db_row=row_with(payload="[]"),
        reason="not_as_written",
        rule="_hold_marked_row:payload_not_object",
        status=503,
    )
    refuse(
        "refuse_payload_non_canonical_order",
        db_row=row_with(payload=json.dumps(dict(reversed(good_obj.items())), separators=(",", ":"))),
        reason="not_as_written",
        rule="_not_as_written:payload_order",
        status=503,
    )
    refuse(
        "refuse_payload_with_spaces",
        db_row=row_with(payload=json.dumps(good_obj, sort_keys=True)),
        reason="not_as_written",
        rule="_not_as_written:payload_spaces",
        status=503,
    )
    refuse(
        "refuse_payload_leading_space",
        db_row=row_with(payload=" " + good_payload),
        reason="not_as_written",
        rule="_not_as_written:payload_leading_space",
        status=503,
    )
    refuse(
        "refuse_payload_trailing_newline",
        db_row=row_with(payload=good_payload + "\n"),
        reason="not_as_written",
        rule="_not_as_written:payload_trailing_newline",
        status=503,
    )
    refuse(
        "refuse_payload_unnecessary_escape",
        db_row=row_with(payload=raw_payload_member("model_id", '"\\u0066ixture-lab/model-v1"')),
        reason="not_as_written",
        rule="_not_as_written:payload_escape",
        status=503,
    )
    refuse(
        "refuse_payload_duplicate_key",
        db_row=row_with(payload=dup_payload_member("workspace_id", "other")),
        reason="not_as_written",
        rule="_hold_marked_row:duplicate_key",
        status=503,
    )
    refuse(
        "refuse_payload_unknown_member",
        db_row=row_with(payload=mut_payload({"unknown_member": "x"})),
        reason="not_as_written",
        rule="_not_as_written:unknown_member",
        status=503,
    )
    refuse(
        "refuse_payload_missing_required",
        db_row=row_with(payload=mut_payload({}, drop=("stage_d_boot_kid",))),
        reason="not_as_written",
        rule="_not_as_written:missing_stage_d_boot_kid",
        status=503,
    )
    refuse(
        "refuse_payload_explicit_null_optional",
        db_row=row_with(payload=mut_payload({"region": None})),
        reason="not_as_written",
        rule="_not_as_written:explicit_null",
        status=503,
    )
    refuse(
        "refuse_payload_empty_tags",
        db_row=row_with(payload=mut_payload({"tags": {}})),
        reason="not_as_written",
        rule="_not_as_written:empty_tags",
        status=503,
    )
    # Row estimate is 1 so that True == 1 under lax coercion; only strict int
    # validation separates bool from int.
    est_one_auth = _auth(
        "gwa-edge-refuse-bool-int",
        estimated_microdollars=1,
        region="us-central1",
        requested_model_id=MODEL_ID,
    )
    est_one_obj = json.loads(_authorization_payload_json(est_one_auth))
    refuse(
        "refuse_payload_bool_as_int",
        db_row=_db_row_from_auth(
            est_one_auth,
            payload_override=mut_payload({"estimated_microdollars": True}, base_obj=est_one_obj),
        ),
        ticket_auth=est_one_auth,
        reason="not_as_written",
        rule="_hold_marked_row:strict_int_bool",
        status=503,
    )
    refuse(
        "refuse_payload_float_as_int",
        db_row=row_with(payload=mut_payload({"estimated_microdollars": 1000.0})),
        reason="not_as_written",
        rule="_hold_marked_row:strict_int_float",
        status=503,
    )
    refuse(
        "refuse_payload_has_zero_reap_at",
        db_row=row_with(payload=mut_payload({"zero_reap_at": "2026-10-14T12:01:00Z"})),
        reason="not_as_written",
        rule="_not_as_written:zero_reap_at_in_payload",
        status=503,
    )
    refuse(
        "refuse_payload_has_lease_id",
        db_row=row_with(payload=mut_payload({"lease_id": LEASE_ID})),
        reason="not_as_written",
        rule="_not_as_written:lease_id_in_payload",
        status=503,
    )
    refuse(
        "refuse_payload_lone_surrogate",
        db_row=row_with(payload=mut_payload({"idempotency_key": "key\ud800"})),
        reason="not_as_written",
        rule="_hold_marked_row:payload_lone_surrogate",
        status=503,
    )
    refuse(
        "refuse_payload_int_over_int64",
        db_row=row_with(payload=mut_payload({"stage_d_prompt_tokens": 2**63})),
        reason="not_as_written",
        rule="not_admitted_so:fits_a_row_int64",
        status=503,
    )

    # Column disagrees with payload (one column at a time).
    col_mismatches: list[tuple[str, dict[str, Any]]] = [
        ("refuse_col_workspace_mismatch", {"workspace_id": "ws-other"}),
        ("refuse_col_key_hash_mismatch", {"key_hash": "key-other"}),
        ("refuse_col_reservation_id_mismatch", {"reservation_id": "res-other"}),
        ("refuse_col_model_id_mismatch", {"model_id": ALT_MODEL_ID}),
        ("refuse_col_provider_mismatch", {"provider": ALT_PROVIDER_SLUG}),
        ("refuse_col_usage_type_mismatch", {"usage_type": "BYOK"}),
        ("refuse_col_estimated_mismatch", {"estimated_microdollars": 2_000}),
        (
            "refuse_col_created_at_mismatch",
            {"created_at": dt.datetime(2026, 10, 14, 12, 0, 1, tzinfo=dt.UTC)},
        ),
        (
            "refuse_col_created_at_sub_microsecond",
            {"created_at": DatetimeWithNanoseconds.from_rfc3339("2026-10-14T12:00:00.000000001Z")},
        ),
        ("refuse_col_idempotency_fingerprint_mismatch", {"idempotency_fingerprint": "00" * 32}),
        ("refuse_col_pricing_snapshot_mismatch", {"pricing_snapshot": "{}"}),
        ("refuse_col_stage_d_boot_kid_mismatch", {"stage_d_boot_kid": "boot-other"}),
        ("refuse_col_invocation_nonce_mismatch", {"invocation_nonce": "nonce-other"}),
        (
            "refuse_col_gateway_request_id_mismatch",
            {"gateway_request_id": "rlog_ffffffffffffffffffffffffffffffff"},
        ),
    ]
    for case_name, cols in col_mismatches:
        refuse(
            case_name,
            db_row=row_with(cols=cols),
            reason="not_as_written",
            rule=f"_not_as_written:column_{next(iter(cols))}",
            status=503,
        )

    # Corrupt settled state or partial end on open row.
    refuse(
        "refuse_col_settled_true_alone",
        db_row=row_with(cols={"settled": True}),
        reason="not_as_written",
        rule="_not_as_written:settled_column_mismatch",
        status=503,
    )
    # Settled columns are populated while payload still holds settled=false, so
    # Go reaches the payload["settled"] check inside rowHasEndedShape.
    refuse(
        "refuse_settled_cols_with_payload_settled_false",
        db_row=row_with(
            cols={
                "settled": True,
                "finalization_outcome": "settled",
                "finalized_cost_microdollars": 200,
            }
        ),
        reason="not_as_written",
        rule="_not_as_written:settled_payload_false",
        status=503,
    )
    refuse(
        "refuse_settled_true_without_end",
        db_row=row_with(payload=mut_payload({"settled": True}), cols={"settled": True}),
        reason="not_as_written",
        rule="_ended_as_written:settled_without_end",
        status=503,
    )
    refuse(
        "refuse_open_with_zero_reap_at",
        db_row=row_with(cols={"zero_reap_at": dt.datetime(2026, 10, 14, 12, 1, 0, tzinfo=dt.UTC)}),
        reason="not_as_written",
        rule="_ended_as_written:open_with_zero_reap_at",
        status=503,
    )
    refuse(
        "refuse_open_with_finalized_generation_id_col",
        db_row=row_with(cols={"finalized_generation_id": generation_id_for_authorization(base.id)}),
        reason="not_as_written",
        rule="_not_as_written:open_with_finalized_generation_id",
        status=503,
    )
    refuse(
        "refuse_open_with_finalization_outcome",
        db_row=row_with(
            payload=mut_payload({"finalization_outcome": "settled"}),
            cols={"finalization_outcome": "settled"},
        ),
        reason="not_as_written",
        rule="_ended_as_written:open_with_finalization_outcome",
        status=503,
    )
    refuse(
        "refuse_open_with_finalized_cost",
        db_row=row_with(
            payload=mut_payload({"finalized_cost_microdollars": 10}),
            cols={"finalized_cost_microdollars": 10},
        ),
        reason="not_as_written",
        rule="_ended_as_written:open_with_finalized_cost",
        status=503,
    )
    refuse(
        "refuse_open_with_finalized_usage_type",
        db_row=row_with(payload=mut_payload({"finalized_usage_type": "Credits"})),
        reason="not_as_written",
        rule="_ended_as_written:open_with_finalized_usage_type",
        status=503,
    )
    refuse(
        "refuse_open_with_finalized_input_tokens",
        db_row=row_with(payload=mut_payload({"finalized_input_tokens": 10})),
        reason="not_as_written",
        rule="_ended_as_written:open_with_finalized_input_tokens",
        status=503,
    )

    # Heartbeat column and payload checks.
    full_beats = {
        "started_at": dt.datetime(2026, 10, 14, 12, 0, 1, tzinfo=dt.UTC),
        "heartbeat_seq": 1,
        "heartbeat_at": dt.datetime(2026, 10, 14, 12, 0, 2, tzinfo=dt.UTC),
        "heartbeat_hash": "cd" * 32,
        "selected_endpoint_id": ENDPOINT_ID,
        "delivered_usage": '{"input_tokens":10}',
    }
    refuse(
        "refuse_heartbeat_seq_negative",
        db_row=row_with(cols={"heartbeat_seq": -1}),
        reason="not_as_written",
        rule="_not_as_written:heartbeat_seq_negative",
        status=503,
    )
    refuse(
        "refuse_heartbeat_seq_zero_with_started_at",
        db_row=row_with(cols={"started_at": dt.datetime(2026, 10, 14, 12, 0, 1, tzinfo=dt.UTC)}),
        reason="not_as_written",
        rule="_not_as_written:heartbeat_col_without_seq",
        status=503,
    )
    for missing_col in (
        "started_at",
        "heartbeat_at",
        "heartbeat_hash",
        "selected_endpoint_id",
        "delivered_usage",
    ):
        cols = {**full_beats, missing_col: None}
        refuse(
            f"refuse_heartbeat_seq_positive_missing_{missing_col}",
            db_row=row_with(cols=cols),
            reason="not_as_written",
            rule=f"_not_as_written:heartbeat_missing_{missing_col}",
            status=503,
        )
    refuse(
        "refuse_open_payload_heartbeat_seq_nonzero",
        db_row=row_with(payload=mut_payload({"heartbeat_seq": 1})),
        reason="not_as_written",
        rule="_not_as_written:open_payload_heartbeat_seq",
        status=503,
    )
    refuse(
        "refuse_open_payload_heartbeat_seq_absent",
        db_row=row_with(payload=mut_payload({}, drop=("heartbeat_seq",))),
        reason="not_as_written",
        rule="_not_as_written:open_payload_heartbeat_seq_absent",
        status=503,
    )
    refuse(
        "refuse_open_payload_has_started_at",
        db_row=row_with(payload=mut_payload({"started_at": "2026-10-14T12:00:01Z"})),
        reason="not_as_written",
        rule="_not_as_written:open_payload_started_at",
        status=503,
    )

    # Admission, Stage D, lease and candidate invariants.
    refuse(
        "refuse_lease_id_null",
        db_row=row_with(cols={"lease_id": None}),
        reason="not_as_written",
        rule="_not_as_written:lease_id_null",
        status=503,
    )
    refuse(
        "refuse_fastpath_envelope_empty",
        db_row=row_with(payload=mut_payload({"fastpath_envelope": ""})),
        reason="not_as_written",
        rule="_not_as_written:fastpath_envelope_empty",
        status=503,
    )
    refuse(
        "refuse_fastpath_envelope_absent",
        db_row=row_with(payload=mut_payload({}, drop=("fastpath_envelope",))),
        reason="not_as_written",
        rule="_not_as_written:fastpath_envelope_absent",
        status=503,
    )
    refuse(
        "refuse_settlement_deferred_home",
        db_row=row_with(payload=mut_payload({"settlement": "deferred_home"})),
        reason="not_as_written",
        rule="_not_as_written:settlement",
        status=503,
    )
    refuse(
        "refuse_usage_type_byok",
        db_row=row_with(
            payload=mut_payload({"usage_type": "BYOK"}),
            cols={"usage_type": "BYOK"},
        ),
        reason="not_as_written",
        rule="not_admitted_so:usage_type_byok",
        status=503,
    )
    refuse(
        "refuse_stage_d_reason_not_ok",
        db_row=row_with(payload=mut_payload({"stage_d_reason": "not_streaming"})),
        reason="not_as_written",
        rule="not_admitted_so:stage_d_reason",
        status=503,
    )
    refuse(
        "refuse_pricing_snapshot_absent",
        db_row=row_with(
            payload=mut_payload({}, drop=("pricing_snapshot",)),
            cols={"pricing_snapshot": None},
        ),
        reason="not_as_written",
        rule="_let_in_as_written:pricing_snapshot_absent",
        status=503,
    )
    spaced_prices = json.dumps(json.loads(str(base.pricing_snapshot)), sort_keys=True)
    refuse(
        "refuse_pricing_snapshot_non_canonical",
        db_row=row_with(
            payload=mut_payload({"pricing_snapshot": spaced_prices}),
            cols={"pricing_snapshot": spaced_prices},
        ),
        reason="not_as_written",
        rule="not_admitted_so:pricing_snapshot_non_canonical",
        status=503,
    )
    two_prices = canonical_pricing_snapshot(_pricing_doc([BASE_ENDPOINT, ALT_ENDPOINT]))
    refuse(
        "refuse_pricing_snapshot_extra_candidate",
        db_row=row_with(
            payload=mut_payload({"pricing_snapshot": two_prices}),
            cols={"pricing_snapshot": two_prices},
        ),
        reason="not_as_written",
        rule="_let_in_as_written:pricing_snapshot_mismatch",
        status=503,
    )
    refuse(
        "refuse_stage_d_prompt_tokens_absent",
        db_row=row_with(payload=mut_payload({}, drop=("stage_d_prompt_tokens",))),
        reason="not_as_written",
        rule="not_admitted_so:stage_d_prompt_tokens_absent",
        status=503,
    )
    refuse(
        "refuse_stage_d_prompt_tokens_negative",
        db_row=row_with(payload=mut_payload({"stage_d_prompt_tokens": -1})),
        reason="not_as_written",
        rule="not_admitted_so:stage_d_prompt_tokens_negative",
        status=503,
    )
    refuse(
        "refuse_stage_d_max_output_tokens_absent",
        db_row=row_with(payload=mut_payload({}, drop=("stage_d_max_output_tokens",))),
        reason="not_as_written",
        rule="not_admitted_so:stage_d_max_output_tokens_absent",
        status=503,
    )
    refuse(
        "refuse_stage_d_max_output_tokens_zero",
        db_row=row_with(payload=mut_payload({"stage_d_max_output_tokens": 0})),
        reason="not_as_written",
        rule="not_admitted_so:stage_d_max_output_tokens_zero",
        status=503,
    )
    refuse(
        "refuse_gateway_request_id_bad_form",
        db_row=row_with(
            payload=mut_payload({"gateway_request_id": "rlog_bad"}),
            cols={"gateway_request_id": "rlog_bad"},
        ),
        reason="not_as_written",
        rule="not_admitted_so:gateway_request_id",
        status=503,
    )
    refuse(
        "refuse_stage_d_boot_kid_empty",
        db_row=row_with(
            payload=mut_payload({"stage_d_boot_kid": ""}),
            cols={"stage_d_boot_kid": ""},
        ),
        reason="not_as_written",
        rule="not_admitted_so:stage_d_boot_kid_empty",
        status=503,
    )
    refuse(
        "refuse_end_of_life_absent",
        db_row=row_with(payload=mut_payload({}, drop=("fastpath_end_of_life",))),
        reason="not_as_written",
        rule="not_admitted_so:fastpath_end_of_life_absent",
        status=503,
    )
    for label, text in (
        ("zero_micros", "2026-10-14T14:00:00.000000Z"),
        ("plus_zero", "2026-10-14T14:00:00+00:00"),
        ("lower_z", "2026-10-14T14:00:00z"),
        ("offset_plus_2400", "2026-10-15T14:00:00+24:00"),
        ("offset_minus_2400", "2026-10-13T14:00:00-24:00"),
    ):
        refuse(
            f"refuse_end_of_life_{label}",
            db_row=row_with(payload=mut_payload({"fastpath_end_of_life": text})),
            reason="not_as_written",
            rule=f"not_admitted_so:fastpath_end_of_life_{label}",
            status=503,
        )
    refuse(
        "refuse_partner_requested_model",
        db_row=row_with(payload=mut_payload({"requested_model_id": "parasail/liberty-2.0"})),
        reason="not_as_written",
        rule="not_admitted_so:partner_requested_model",
        status=503,
    )
    refuse(
        "refuse_partner_requested_model_padded_case",
        db_row=row_with(payload=mut_payload({"requested_model_id": "\x1fPARASAIL/LIBERTY-2.0\x1f"})),
        reason="not_as_written",
        rule="not_admitted_so:partner_requested_model_space_case",
        status=503,
    )
    refuse(
        "refuse_partner_idempotency_key",
        db_row=row_with(payload=mut_payload({"idempotency_key": "partner:parasail-liberty-2.0:abc"})),
        reason="not_as_written",
        rule="not_admitted_so:partner_idempotency_key",
        status=503,
    )
    refuse(
        "refuse_native_batch_idempotency_key",
        db_row=row_with(payload=mut_payload({"idempotency_key": "tr-native-batch:abc"})),
        reason="not_as_written",
        rule="not_admitted_so:native_batch_idempotency_key",
        status=503,
    )
    for case_name, changes in (
        ("refuse_key_reserved_nonzero", {"key_reserved_microdollars": 1}),
        ("refuse_rampart_fee_nonzero", {"rampart_fee_basis_points": 10}),
        ("refuse_app_markup_nonzero", {"app_markup_basis_points": 100}),
        ("refuse_receipt_fee_nonzero", {"receipt_fee_basis_points": 1200}),
        ("refuse_custom_model_markup_nonzero", {"custom_model_markup_basis_points": 50}),
        ("refuse_additional_cost_nonzero", {"additional_cost_reservation_microdollars": 1}),
        ("refuse_native_batch_eligible_true", {"native_batch_eligible": True}),
        ("refuse_custom_model_id_set", {"custom_model_id": "cm-1"}),
        ("refuse_user_provided_model_id_set", {"user_provided_model_id": "upm-1"}),
        ("refuse_video_pricing_snapshot_set", {"video_pricing_snapshot": "{}"}),
    ):
        refuse(
            case_name,
            db_row=row_with(payload=mut_payload(changes)),
            reason="not_as_written",
            rule=f"not_admitted_so:{case_name}",
            status=503,
        )
    let_in_cases: tuple[tuple[str, str, dict[str, Any]], ...] = (
        ("refuse_endpoint_id_mismatch", "endpoint_id_mismatch", {"endpoint_id": ALT_ENDPOINT_ID}),
        (
            "refuse_candidate_models_length_mismatch",
            "candidate_models_length_mismatch",
            {"candidate_model_ids": [MODEL_ID, ALT_MODEL_ID]},
        ),
    )
    for case_name, detail, cand_changes in let_in_cases:
        refuse(
            case_name,
            db_row=row_with(payload=mut_payload(cand_changes)),
            reason="not_as_written",
            rule=f"_let_in_as_written:{detail}",
            status=503,
        )
    # First candidate matches model/provider/prepaid so only the per-candidate
    # prepaid suffix check rejects the second candidate's /byok suffix.
    byok_ep = f"{ALT_MODEL_ID}@{ALT_PROVIDER_SLUG}/byok"
    two_cand_prices = json.loads(canonical_pricing_snapshot(_pricing_doc([BASE_ENDPOINT, ALT_ENDPOINT])))
    two_cand_prices["candidates"][1]["endpoint_id"] = byok_ep
    byok_prices_text = canonical_pricing_snapshot(two_cand_prices)
    refuse(
        "refuse_candidate_endpoint_byok",
        db_row=row_with(
            payload=mut_payload(
                {
                    "candidate_model_ids": [MODEL_ID, ALT_MODEL_ID],
                    "candidate_endpoint_ids": [ENDPOINT_ID, byok_ep],
                    "pricing_snapshot": byok_prices_text,
                }
            ),
            cols={"pricing_snapshot": byok_prices_text},
        ),
        reason="not_as_written",
        rule="_let_in_as_written:candidate_endpoint_byok",
        status=503,
    )

    # -- 4. Not the ticket's (_ticketed_row -> 401) --
    refuse(
        "refuse_ticket_workspace_mismatch",
        db_row=_db_row_from_auth(base),
        ticket_auth=dataclasses.replace(base, workspace_id="ws-other"),
        reason="not_the_tickets",
        rule="_ticketed_row:workspace_id",
        status=401,
    )
    refuse(
        "refuse_ticket_key_hash_mismatch",
        db_row=_db_row_from_auth(base),
        ticket_auth=dataclasses.replace(base, key_hash="key-other"),
        reason="not_the_tickets",
        rule="_ticketed_row:key_hash",
        status=401,
    )
    refuse(
        "refuse_ticket_reservation_mismatch",
        db_row=_db_row_from_auth(base),
        ticket_auth=dataclasses.replace(base, credit_reservation_id="res-other"),
        reason="not_the_tickets",
        rule="_ticketed_row:reservation_id",
        status=401,
    )
    refuse(
        "refuse_row_reservation_missing",
        db_row=row_with(
            payload=mut_payload({}, drop=("credit_reservation_id",)),
            cols={"reservation_id": None},
        ),
        reason="not_the_tickets",
        rule="_ticketed_row:reservation_id_missing",
        status=401,
    )
    refuse(
        "refuse_ticket_nonce_mismatch",
        db_row=_db_row_from_auth(base),
        ticket_auth=dataclasses.replace(base, invocation_nonce="nonce-other"),
        reason="not_the_tickets",
        rule="_ticketed_row:invocation_nonce",
        status=401,
    )
    refuse(
        "refuse_row_nonce_missing",
        db_row=row_with(
            payload=mut_payload({}, drop=("invocation_nonce",)),
            cols={"invocation_nonce": None},
        ),
        reason="not_the_tickets",
        rule="_ticketed_row:invocation_nonce_missing",
        status=401,
    )

    # -- 5. Not let in (_let_in -> 401, intent length cap -> 400) --
    refuse(
        "refuse_endpoint_not_in_candidates",
        db_row=_db_row_from_auth(base),
        snapshot=_billing_snapshot([BASE_ENDPOINT, ALT_ENDPOINT]),
        selected_endpoint=ALT_ENDPOINT_ID,
        reason="not_let_in",
        rule="_let_in:endpoint_not_in_candidates",
        status=401,
    )
    # Row admits model "other-lab/model@v2" at "other-provider"
    # (endpoint "other-lab/model@v2@other-provider/prepaid"). The snapshot
    # splits the same endpoint string at the earlier "@" so
    # model + "@" + provider + "/prepaid" == endpoint still holds and only the
    # candidate model match refuses it.
    alt_auth = _auth(
        "gwa-edge-refuse-model-split",
        endpoints=[ALT_ENDPOINT],
        region="us-central1",
        requested_model_id=ALT_MODEL_ID,
    )
    wrong_model_snap_dict = _billing_snapshot([ALT_ENDPOINT]).model_dump(mode="json")
    wrong_model_snap_dict["candidates"][0]["model_id"] = "other-lab/model"
    wrong_model_snap_dict["candidates"][0]["provider"] = f"v2@{ALT_PROVIDER_SLUG}"
    wrong_model_snap = billing.parse_snapshot(json.dumps(wrong_model_snap_dict))
    refuse(
        "refuse_model_not_in_candidates",
        db_row=_db_row_from_auth(alt_auth),
        ticket_auth=alt_auth,
        snapshot=wrong_model_snap,
        selected_endpoint=ALT_ENDPOINT_ID,
        provider_names={f"v2@{ALT_PROVIDER_SLUG}": ALT_PROVIDER_NAME},
        reason="not_let_in",
        rule="_let_in:model_not_in_candidates",
        status=401,
    )
    # -- 6. Body refused in intent before the row is read (intent -> 400) --
    # Selected endpoint exactly 129 characters (model is <= 128 chars, boundary
    # beside endpoint_at_128_chars).
    long_ep_model = "fixture-lab/" + "m" * 92
    long_ep = _endpoint(long_ep_model, PROVIDER_SLUG)
    assert len(long_ep.model_id) <= 128 and len(long_ep.id) == 129
    long_ep_auth = _auth("gwa-edge-long-ep", endpoints=[long_ep])
    refuse(
        "refuse_endpoint_over_128_chars",
        db_row=_db_row_from_auth(long_ep_auth),
        ticket_auth=long_ep_auth,
        snapshot=_billing_snapshot([long_ep]),
        selected_endpoint=long_ep.id,
        reason="body",
        rule="intent:endpoint_id_over_128",
        status=400,
    )
    # Selected model exactly 129 characters while selected endpoint stays <= 128
    # characters so only the model length bound refuses it.
    long_model_id = "fixture-lab/" + "x" * 117
    assert len(long_model_id) == 129 and len(ENDPOINT_ID) <= 128
    long_model_snap_dict = base_snap.model_dump(mode="json")
    long_model_snap_dict["candidates"][0]["model_id"] = long_model_id
    long_model_snap = billing.parse_snapshot(json.dumps(long_model_snap_dict))
    refuse(
        "refuse_model_over_128_chars",
        db_row=_db_row_from_auth(base),
        ticket_auth=base,
        snapshot=long_model_snap,
        selected_endpoint=ENDPOINT_ID,
        reason="body",
        rule="intent:model_id_over_128",
        status=400,
    )

    # A leased non-streaming or messages row never carries the second heartbeat mark.
    refuse(
        "refuse_leased_not_streaming_second_mark",
        db_row=row_with(
            payload=mut_payload({"stage_d_reason": NOT_STREAMING_SNAPSHOT_REASON, "lease_mark": "settle,hb"}),
            cols={"lease_mark": "settle,hb"},
        ),
        reason="not_as_written",
        rule="not_admitted_so:lease_mark_not_streaming_second_mark",
        status=503,
    )
    refuse(
        "refuse_leased_messages_second_mark",
        db_row=row_with(
            payload=mut_payload({"stage_d_reason": MESSAGES_SNAPSHOT_REASON, "lease_mark": "settle,hb"}),
            cols={"lease_mark": "settle,hb"},
        ),
        reason="not_as_written",
        rule="not_admitted_so:lease_mark_messages_second_mark",
        status=503,
    )

    return out


def cases() -> list[dict[str, Any]]:
    """Every good and refused edge settle case, in a fixed order."""
    return [*_good_cases(), *_activity_cases(), *_refused_cases()]


def render() -> str:
    """One JSON case per line so a diff shows only the cases that changed."""
    lines = [json.dumps(case, sort_keys=True, separators=(",", ":")) for case in cases()]
    return "[\n" + ",\n".join(lines) + "\n]\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
