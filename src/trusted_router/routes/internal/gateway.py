"""/internal/gateway/{authorize,settle,refund} — the cross-request
reservation handle the attested gateway uses.

Authorize reserves credits + per-key spend cap and returns an
authorization id. Settle and refund land on a separate request from
the authorize call (the enclave settles after streaming finishes).
The reservation is one-shot: a second settle on the same authorization
returns already_settled=True without double-charging.
"""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import functools
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from functools import lru_cache
from itertools import product
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast
from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from trusted_router import catalog as model_catalog
from trusted_router import design_billing, design_jobs, featherless_on_demand, provider_choice
from trusted_router import openai_service_tiers as _openai_service_tiers
from trusted_router import provider_contracts as _provider_contracts
from trusted_router import routing as _routing
from trusted_router import stage_d as _stage_d
from trusted_router.acquisition import (
    record_free_credit_exhausted_safely,
    record_successful_api_call_safely,
)
from trusted_router.app_markup_billing import (
    APP_MARKUP_APP_ID_SETTLE_FIELD,
    APP_MARKUP_OWNER_SETTLE_FIELD,
    APP_MARKUP_PAYOUT_SETTLE_FIELD,
    app_markup_microdollars,
    app_markup_microdollars_from_charge,
    app_markup_owner_share_microdollars,
    app_markup_payout_event_id,
)
from trusted_router.auth import SettingsDep, is_api_key_expired
from trusted_router.authorize_candidates import (
    ADDITIONAL_COST_ROUTE_TYPES as _ADDITIONAL_COST_ROUTE_TYPES,
)
from trusted_router.authorize_candidates import (
    CandidateRequest,
    NamedChainRefusal,
    available_from_gateway,
    finish_candidates,
    openai_priority_applies,
    plan_route,
    require_rerank_route,
    resolve_candidates,
)
from trusted_router.authorize_candidates import (
    endpoint_cost_microdollars as _endpoint_cost_microdollars,
)
from trusted_router.authorize_candidates import (
    endpoint_cost_microdollars_from_document as _endpoint_cost_microdollars_from_document,
)
from trusted_router.byok_crypto import byok_cache_key, encrypted_secret_payload
from trusted_router.catalog import (
    MODELS,
    PRIVATE_PROXY_MODEL_TARGETS,
    PROVIDERS,
    Model,
    ModelEndpoint,
    default_endpoint_for_model,
    effective_endpoint,
    endpoint_for_id,
    endpoint_meets_privacy_requirement,
    endpoint_provider_and_model,
    endpoint_zero_data_retention,
)
from trusted_router.catalog import (
    MONITOR_MODEL_ID as MONITOR_MODEL_ID,
)
from trusted_router.client_context import parse_client_context, parse_gateway_request_id
from trusted_router.config import Settings, get_settings, in_v2_cohort
from trusted_router.credit_refusal_read import (
    CreditRefusalRead,
    LeaseUnderFloor,
    credit_refusal_read_headers,
)
from trusted_router.custom_model_billing import (
    USER_MODEL_ID_SETTLE_FIELD,
    USER_MODEL_OWNER_SETTLE_FIELD,
    USER_MODEL_PAYOUT_SETTLE_FIELD,
    custom_model_cost_microdollars,
    owner_share_microdollars,
    user_model_payout_event_id,
)
from trusted_router.custom_model_markup_billing import (
    CUSTOM_MODEL_MARKUP_CHARGE_SETTLE_FIELD,
    CUSTOM_MODEL_MARKUP_ID_SETTLE_FIELD,
    CUSTOM_MODEL_MARKUP_OWNER_SETTLE_FIELD,
    CUSTOM_MODEL_MARKUP_PAYOUT_SETTLE_FIELD,
    collected_custom_model_markup_microdollars,
    custom_model_markup_microdollars,
    custom_model_markup_owner_share_microdollars,
    custom_model_markup_payout_event_id,
)
from trusted_router.domains import request_control_origin
from trusted_router.errors import api_error, assert_workspace_billing_active, expected_api_error
from trusted_router.gateway_boot import (
    BootAuthHeader,
    GatewayBoot,
    parse_boot_auth_header,
    verify_boot_auth,
    verify_boot_signature,
)
from trusted_router.gateway_confidential_routes import gateway_supports_floor
from trusted_router.gateway_timing import (
    gateway_phase,
    gateway_timing_phase,
    timed_gateway_async,
    timed_gateway_sync,
    worker_continuation,
)
from trusted_router.low_cost import (
    LOW_COST_ALLOWED_ROUTE_TYPES,
    filter_low_cost_candidates,
    low_cost_scope_error,
)
from trusted_router.model_aliases import names_router_model
from trusted_router.money import format_money_precise, money_pair
from trusted_router.oauth_app_policy import oauth_app_is_effectively_suspended
from trusted_router.openai_safety import owner_digest, valid_digest
from trusted_router.partner_billing import (
    NATIVE_BATCH_IDEMPOTENCY_PREFIX,
    PARASAIL_LIBERTY_2_0_MODEL_ID,
    PARTNER_OPERATOR_COST_SETTLE_FIELD,
    PartnerBillingMode,
    partner_billing_mode,
    partner_cost_microdollars,
)
from trusted_router.polyphemus import LEGACY_SELECTOR_FEE_MICRODOLLARS
from trusted_router.polyphemus import MODEL_ID as POLYPHEMUS_MODEL_ID
from trusted_router.polyphemus import SELECT_ROUTE_TYPE as POLYPHEMUS_SELECT_ROUTE_TYPE
from trusted_router.post_commit import defer_post_commit
from trusted_router.pricing import (
    RAMPART_FEE_BASIS_POINTS,
    SIGNED_RECEIPT_TOTAL_FEE_BASIS_POINTS,
    rampart_charge_microdollars,
    signed_receipt_price_microdollars,
)
from trusted_router.provider_compat import byok_storage_provider_candidates
from trusted_router.provider_contracts import (
    SPONSORED_PROVIDER_MODELS,
    provider_model_has_private_price_tier_basis,
    provider_model_uses_passthrough_retail_price,
)
from trusted_router.provider_locations import inference_location_metadata
from trusted_router.provider_reliability import is_provider_funding_failure
from trusted_router.receipt_keys import (
    AWS_ATTESTATION_KIND,
    AZURE_ATTESTATION_KIND,
    GCP_ATTESTATION_KIND,
    attestation_commits_to_jwk,
    gcp_attestation_image_digest,
    normalize_receipt_jwk,
    receipt_kid,
    verify_gcp_attestation_chain,
)
from trusted_router.regions import choose_region, region_payload
from trusted_router.request_attribution import (
    InvalidAttribution,
    validate_request_attribution,
)
from trusted_router.request_tags import InvalidTags, merge_tags, tags_match, validate_tags
from trusted_router.retired_models import reject_retired_models
from trusted_router.routes.internal._shared import cloud_trace_id as _cloud_trace_id
from trusted_router.routes.internal._shared import log_value as _log_value
from trusted_router.routes.internal._shared import require_internal_gateway
from trusted_router.routing import (
    RoutePreferences,
    _required_privacy_postures,
    canonical_model_id,
    endpoint_supports_input_modalities,
    native_model_id_target,
    provider_route_preferences,
    resolved_route_preferences,
)
from trusted_router.routing_state import ROUTING_STATE, Affinity
from trusted_router.schemas import (
    GatewayAuthorizeRequest,
    GatewayAuthorizeResponse,
    GatewayBootRegistrationRequest,
    GatewayHeartbeatRequest,
    GatewaySettleRequest,
    GatewaySettleResponse,
    GatewayValidateRequest,
)
from trusted_router.scopes import (
    BATCH_SCOPE,
    SCOPE_INFERENCE,
    batch_marked,
    batch_only,
    low_cost_only,
)

# Stable injected ports also consumed by the byte-pinned gateway regression oracle.
from trusted_router.security import lookup_hash_api_key as lookup_hash_api_key
from trusted_router.services import fastpath_frontdoor as _fastpath
from trusted_router.services import (
    fastpath_marks,
    federation,
    leased_wire,
    managed_key_cutovers,
    shape_counts,
    starter_session_gate,
)
from trusted_router.services.broadcast import (
    drain_broadcast_queue,
    enqueue_metadata_broadcast,
    gateway_destination_payload,
    should_drain_inline,
)
from trusted_router.services.federation import FederationClient, FederationUnavailable
from trusted_router.services.keyed_admission import KeyedConcurrencyAdmission
from trusted_router.services.receipt_key_collector import collect_receipt_keys
from trusted_router.services.settle_outbox_apply import normalized_prompt_accounting
from trusted_router.services.settle_outbox_drain import (
    drain_settle_outbox,
    reconcile_expired_leases,
    spanner_settle_outbox,
)
from trusted_router.services.user_model_gateway_health import (
    record_user_model_gateway_result,
)
from trusted_router.services.user_model_slots import (
    release_user_model_slot,
)
from trusted_router.speech import SPEECH_MODELS
from trusted_router.stage_d import (
    ESTIMATED_USAGE_SNAPSHOT_MODELS,
    ESTIMATED_USAGE_SNAPSHOT_REASON,
    FETCH_SNAPSHOT_REASON,
    SPEECH_SNAPSHOT_REASON,
    TRANSCRIPTION_SNAPSHOT_REASON,
    billing_pricing_snapshot,
    canonical_pricing_snapshot,
    endpoint_pricing_candidate,
    endpoint_pricing_document,
    parse_pricing_snapshot,
)
from trusted_router.storage import (
    STORE,
    Generation,
    ProviderBenchmarkSample,
    typed_billing_store,
)
from trusted_router.storage_custom_models import (
    normalize_user_provided_model_id,
)
from trusted_router.storage_errors import (
    CreditHeadroomRaced,
    CreditRebalanceBusy,
    DeferredSettlementCapReached,
    LeasedOutcomeUnknown,
    StoreConflict,
    ZeroReapAsyncIntentPresent,
    ZeroReapAuthorizationSettled,
    ZeroReapIntentConflict,
    conflict_store_error_types,
    is_transient_store_error,
    transient_store_error_types,
)
from trusted_router.storage_gcp_authorize import ReapPassResult
from trusted_router.storage_gcp_io import spanner_rpc_budget
from trusted_router.storage_gcp_request_records import AuthorizationDataError
from trusted_router.storage_gcp_settle_outbox import (
    ENQ_EXISTS_TERMINAL,
    ENQ_INSERTED,
    ENQ_LEASED,
    ENQ_REFRESHED,
)
from trusted_router.storage_gcp_stage_d import evaluate_heartbeat_pure
from trusted_router.storage_models import (
    SYNTHETIC_APP_NAME,
    AmbiguousGatewayRequestId,
    ApiKey,
    AppMarkupPayout,
    ByokProviderConfig,
    CustomModelMarkupPayout,
    GatewayAuthorization,
    Reservation,
    SettleOutboxRow,
    TypedFinalizeResult,
    UserModelPayout,
    Workspace,
    decode_auth_record,
    generation_id_for_authorization,
    is_synthetic_metadata,
    iso_now,
    workspace_billing_paused,
)
from trusted_router.storage_models import (
    authorization_is_synthetic as _authorization_is_synthetic,
)
from trusted_router.synthetic.fleet import record_heartbeat
from trusted_router.synthetic.funding import ensure_monitor_funding, monitor_lookup_hash
from trusted_router.transcription import (
    MAX_INPUT_TOKENS as TRANSCRIPTION_MAX_INPUT_TOKENS,
)
from trusted_router.transcription import (
    MAX_OUTPUT_TOKENS as TRANSCRIPTION_MAX_OUTPUT_TOKENS,
)
from trusted_router.transcription import TRANSCRIPTION_MODELS
from trusted_router.types import ErrorType, UsageType
from trusted_router.user_model_rules import (
    GATEWAY_RESERVATION_TTL_SECONDS,
    is_owner_fault,
    user_model_gateway_pair,
)
from trusted_router.video_billing import (
    video_cost_microdollars,
    video_pricing_snapshot,
)
from trusted_router.web_fetch import (
    FETCH_MODEL_ID,
    FETCH_ROUTE_TYPE,
    FETCH_UPSTREAM_COST_MICRODOLLARS,
)
from trusted_router.workspace_billing_gate import observe_reserve_pressure, reserve_under_pressure
from trusted_router.workspace_origin_policy import POLICIES, eligible_candidates

if TYPE_CHECKING:
    from trusted_router.services.async_settle_handler import UnavailableReason
    from trusted_router.storage_gcp_stage_d import HeartbeatResult

logger = logging.getLogger(__name__)

# The frozen-main oracles (tests/fakes/shadow_main_routes_internal_gateway.py.txt)
# compile main's route functions against this module's globals. These are the
# names that code read before the candidate pipeline moved to
# authorize_candidates; the live route does not use them.
DECIDE_PATH = model_catalog.DECIDE_PATH
NAMED_DECISION_MODEL_PROVIDERS = model_catalog.NAMED_DECISION_MODEL_PROVIDERS
OPENAI_PRIORITY_MAX_PROMPT_TOKENS = _openai_service_tiers.OPENAI_PRIORITY_MAX_PROMPT_TOKENS
OPENAI_SERVICE_TIERS = _openai_service_tiers.OPENAI_SERVICE_TIERS
openai_priority_cost_microdollars = _openai_service_tiers.openai_priority_cost_microdollars
openai_priority_pricing = _openai_service_tiers.openai_priority_pricing
provider_model_available_from_gateway_region = (
    _provider_contracts.provider_model_available_from_gateway_region
)
_apply_endpoint_provider_filters = _routing._apply_endpoint_provider_filters
chat_route_endpoint_candidates = _routing.chat_route_endpoint_candidates
decide_route_endpoint_candidates = _routing.decide_route_endpoint_candidates
embeddings_route_endpoint_candidates = _routing.embeddings_route_endpoint_candidates
fetch_route_endpoint_candidates = _routing.fetch_route_endpoint_candidates
image_route_endpoint_candidates = _routing.image_route_endpoint_candidates
normalize_routing_inputs = _routing.normalize_routing_inputs
speech_route_endpoint_candidates = _routing.speech_route_endpoint_candidates
transcription_route_endpoint_candidates = _routing.transcription_route_endpoint_candidates
video_route_endpoint_candidates = _routing.video_route_endpoint_candidates
_stage_d_document_cost = _stage_d.endpoint_cost_microdollars_from_document

def _log_home_host(home: str) -> str:
    """The peer plane's HOST only: a configured URL may carry a path, a query,
    or embedded credentials, none of which belong in a log line."""
    try:
        return urlsplit(home).hostname or "<unparseable>"
    except ValueError:
        return "<unparseable>"


REQUEST_METADATA_VERSION = 1
# The enclave stops waiting for response headers after 25 seconds. Preserve the
# transaction layer's 20-second retry budget while leaving five seconds for this
# process to serialize a structured retryable 503 and for network transit.
_BILLING_PATH_SPANNER_BUDGET_SECONDS = 20.0
_AUTHORIZE_ADMISSION = KeyedConcurrencyAdmission()
# Process-local harm limitation: this keeps one key from exhausting this
# instance's Spanner session pool. It cannot stop a fleet-wide settle convoy;
# at the 2026-08-25 incident scale, roughly 76 concurrent settles still survive
# the independent per-instance gates and can contend on the same Spanner key.
_SETTLE_ADMISSION = KeyedConcurrencyAdmission()
_BROADCAST_EMPTY_CACHE_TTL_SECONDS = 60.0
_BROADCAST_EMPTY_CACHE_MAX_ENTRIES = 1_024
_BROADCAST_EMPTY_CACHE: OrderedDict[str, float] = OrderedDict()
_BROADCAST_EMPTY_CACHE_LOCK = threading.Lock()
_STAGE_D_OVERRIDE_LOG_LOCK = threading.Lock()
_STAGE_D_OVERRIDE_LOGGED = False
_BOOT_WIRE_ATTESTATION_KINDS = {
    "aws": AWS_ATTESTATION_KIND,
    "azure": AZURE_ATTESTATION_KIND,
    "gcp": GCP_ATTESTATION_KIND,
}
_NATIVE_BATCH_ROUTE_PREFIX = "batch.native."
_NATIVE_BATCH_BILLED_FRACTION_BPS = {
    "openai": 5_000,
    "parasail": 5_000,
}
_NATIVE_BATCH_PROVIDER_FIELDS = frozenset(
    {
        "order",
        "allow_fallbacks",
        "require_parameters",
        "data_collection",
        "min_privacy",
        "jurisdiction",
        "usage",
        "only",
        "ignore",
        "quantizations",
        "sort",
        "max_price",
    }
)
_SETTLE_REPAIR_FIELDS = frozenset(
    {
        "authorization_id",
        "client",
        "gateway_request_id",
        "actual_input_tokens",
        "actual_output_tokens",
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "cache_creation_1h_input_tokens",
        "service_tier",
        "request_id",
        "finish_reason",
        "status",
        "streamed",
        "usage_estimated",
        "elapsed_seconds",
        "first_token_seconds",
        "first_byte_seconds",
        "time_to_first_token_seconds",
        "time_to_first_byte_seconds",
        "cached_input_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "error_status",
        "error_type",
        "app",
        "model",
        "selected_model",
        "endpoint",
        "selected_endpoint",
        "user",
        "session_id",
        "http_referer",
        "app_categories",
        "route_type",
        "additional_cost_microdollars",
        "video_input_mode",
        "video_duration_seconds",
        "video_resolution",
        "video_aspect_ratio",
        "video_generate_audio",
    }
)

# The fast path's edge (fastpath/internal/edge; docs/design/
# fast-admission-enclave-direct.md, E1) puts its verdict on the boot
# signature in this header: the signature alone, which this route checks
# the same way (verify_boot_signature) beside its own verification, and
# compares. A verdict with nothing to compare (unread, unchecked: the edge
# could not reach one; absent: the request carried no signature) is no
# disagreement.
_EDGE_BOOT_VERDICT_HEADER = "x-tr-edge-boot"
_EDGE_BOOT_VERDICTS_DECIDED = frozenset({"verified", "invalid"})
_EDGE_BOOT_VERDICTS = _EDGE_BOOT_VERDICTS_DECIDED | {"unread", "unchecked", "absent"}


def _compare_edge_boot_verdict(request: Request, kid: str, signed: bool) -> None:
    """An observation: nothing it does reaches the response.

    Each authorize that came through the edge (it carries the verdict
    header) and reaches this comparison is counted, as agree, differ or
    skipped (nothing to compare: unread, unchecked, absent or other; split it by
    the edge= label), so the absence of
    disagreements can be told from the absence of comparisons; a
    disagreement is also a warning. A call rejected before it (internal
    token, key, admission limits) is not counted, and neither is one the
    edge forwarded without a verdict (its own token check failed)."""
    try:
        verdict = request.headers.get(_EDGE_BOOT_VERDICT_HEADER)
        if verdict is None:
            return
        python = "verified" if signed else "invalid"
        if verdict not in _EDGE_BOOT_VERDICTS:
            verdict, result = "other", "skipped"
        elif verdict not in _EDGE_BOOT_VERDICTS_DECIDED:
            result = "skipped"
        else:
            result = "agree" if (verdict == "verified") == signed else "differ"
        logger.info(
            "fastpath edge boot verdict compared result=%s edge=%s python=%s",
            result,
            verdict,
            python,
        )
        if result == "differ":
            logger.warning(
                "fastpath edge boot verdict differs edge=%s python=%s kid=%s path=%s",
                verdict,
                python,
                kid,
                request.url.path,
            )
    except Exception:  # noqa: BLE001 - an observation must not change the response
        return


def _stage_d_accepted_image_digests(
    request: Request,
    settings: Settings,
) -> frozenset[str]:
    """Current signed set plus the explicit, audited break-glass override."""

    accepted: frozenset[str] = frozenset()
    app = request.scope.get("app")
    resolver = getattr(getattr(app, "state", None), "stage_d_policy_resolver", None)
    if resolver is not None:
        resolver.kick()
        accepted = resolver.accepted_image_digests()

    override = settings.stage_d_accepted_gcp_digests
    if override:
        global _STAGE_D_OVERRIDE_LOGGED
        with _STAGE_D_OVERRIDE_LOG_LOCK:
            if not _STAGE_D_OVERRIDE_LOGGED:
                logger.warning(
                    "stage_d.policy_emergency_override digest_count=%s",
                    len(override),
                )
                _STAGE_D_OVERRIDE_LOGGED = True
        accepted = accepted | override
    return accepted


def _register_gateway_boot_sync(
    request: Request,
    body: GatewayBootRegistrationRequest,
    settings: Settings,
) -> dict[str, Any]:
    require_internal_gateway(request, settings)
    try:
        jwk = normalize_receipt_jwk(body.receipt_public_key)
        kid = receipt_kid(jwk)
        if body.kid != kid:
            raise ValueError("kid does not match the receipt public key")
        attestation_kind = _BOOT_WIRE_ATTESTATION_KINDS.get(
            body.attestation_kind,
            body.attestation_kind,
        )
        if not attestation_commits_to_jwk(
            body.attestation_evidence,
            attestation_kind,
            jwk,
        ):
            raise ValueError("attestation does not commit to the receipt public key")
        verified = False
        approved_at_registration = False
        image_digest = ""
        if attestation_kind == GCP_ATTESTATION_KIND:
            verify_gcp_attestation_chain(body.attestation_evidence)
            image_digest = gcp_attestation_image_digest(body.attestation_evidence)
            verified = True
            approved_at_registration = image_digest in _stage_d_accepted_image_digests(
                request,
                settings,
            )
        record = GatewayBoot(
            kid=kid,
            jwk=jwk,
            approved=approved_at_registration,
            verified=verified,
            image_digest=image_digest,
            attestation_kind=attestation_kind,
            registered_at=iso_now(),
            declares_usage_heartbeat=bool(
                body.capabilities is not None and body.capabilities.usage_heartbeat
            ),
            declares_stream_open_heartbeat=bool(
                body.capabilities is not None and body.capabilities.stream_open_heartbeat
            ),
            declares_idempotency_key_source=bool(
                body.capabilities is not None and body.capabilities.idempotency_key_source
            ),
            declares_settle_outbox=bool(
                body.capabilities is not None and body.capabilities.settle_outbox
            ),
            declares_messages_heartbeat=bool(
                body.capabilities is not None and body.capabilities.messages_heartbeat
            ),
        )
        stored = STORE.observe_gateway_boot(record)
    except ValueError as exc:
        raise api_error(400, str(exc), ErrorType.BAD_REQUEST) from exc
    return {"data": {"verified": stored.verified}}


@timed_gateway_async
async def authorize_gateway(
    request: Request,
    body: GatewayAuthorizeRequest,
    settings: Settings,
) -> dict[str, Any]:
    """Async entrypoint for the authorize path.

    The work below is entirely synchronous storage IO (no awaits), so run it in a
    worker thread via ``run_in_threadpool``. Left on the event loop, ONE contended
    workspace's slow authorize/reserve transaction stalls EVERY in-flight request
    sharing the loop (head-of-line blocking) — so unrelated requests fail even
    though they have nothing to do with the slow one. Offloading keeps the loop
    free while this request's blocking storage runs; the response is byte-identical.
    Kept ``async`` so callers/tests await it unchanged.
    """
    subject = body.api_key_lookup_hash or body.api_key_hash
    assert subject is not None  # GatewayAuthorizeRequest validates one identifier.
    observe = (
        settings.gateway_authorize_reserve_backpressure
        and settings.storage_backend == "spanner-clickhouse"
    )
    limit = settings.gateway_authorize_max_in_flight_per_key
    narrowed = observe and limit > 2 and reserve_under_pressure(subject)
    if narrowed:
        limit = 2
    if not _AUTHORIZE_ADMISSION.try_acquire(
        subject,
        limit=limit,
    ):
        logger.warning(
            "billing.authorize_reserve_backpressure" if narrowed else "billing.authorize_admission_limited",
            extra={
                "request_id": getattr(request.state, "request_id", None),
                "key_subject_fingerprint": hashlib.sha256(subject.encode("utf-8")).hexdigest()[:16],
                "limit": limit,
            },
        )
        raise api_error(
            429,
            "Too many concurrent reserves for this API key"
            if narrowed else "Too many concurrent requests for this API key",
            ErrorType.RATE_LIMITED,
            headers={"Retry-After": "1"},
        )
    try:
        try:
            raw_body = await request.body()
        except RuntimeError:
            # Direct unit callers may construct a Request without an ASGI receive
            # channel. Real routed requests always provide the exact cached bytes.
            raw_body = b""
        continuation = worker_continuation() if settings.speculative_provider_shadow_enabled else None
        with observe_reserve_pressure(subject) if observe else nullcontext():
            return await run_in_threadpool(
                cast(Any, _authorize_gateway_sync),  # wrapper consumes the private handoff keyword
                request,
                body,
                settings,
                raw_body,
                **({"_shadow_continuation": continuation} if continuation is not None else {}),
            )
    finally:
        _AUTHORIZE_ADMISSION.release(subject)


@timed_gateway_async
async def settle_gateway(
    request: Request,
    body: GatewaySettleRequest,
    settings: Settings,
    background_tasks: BackgroundTasks | None = None,
) -> dict[str, Any]:
    """Run one settlement off-loop behind the process-local per-key gate."""
    require_internal_gateway(request, settings)
    boot_auth = await _terminal_boot_auth_input(request)
    from trusted_router.services.async_settle_handler import MarkedSettleFrontDoorFailed, unreadable

    try:
        if settings.async_settle_shadow_workspace_ids:
            from trusted_router.services.async_settle_shadow import observe_entry
            return await observe_entry(request, body, settings, background_tasks,
                lambda: run_in_threadpool(_settle_gateway_with_admission_sync, body,
                    settings=settings, background_tasks=background_tasks, _shadow_request=request,
                    _boot_auth=boot_auth), kind="settle")
        return await run_in_threadpool(
            _settle_gateway_with_admission_sync,
            body,
            settings=settings,
            background_tasks=background_tasks,
            _boot_auth=boot_auth,
        )
    except MarkedSettleFrontDoorFailed as exc:
        from trusted_router.routes.settlements import log_settle_frontdoor_failed

        log_settle_frontdoor_failed(exc.authorization_id, trace_id=_cloud_trace_id(request))
        raise
    except AuthorizationDataError as broken:
        raise unreadable(broken) from broken


async def refund_gateway(
    request: Request,
    body: GatewaySettleRequest,
    settings: Settings,
    background_tasks: BackgroundTasks | None = None,
) -> dict[str, Any]:
    """Run one refund off-loop; the settle path with ``success=False``."""
    require_internal_gateway(request, settings)
    boot_auth = await _terminal_boot_auth_input(request)
    from trusted_router.services.async_settle_handler import unreadable

    try:
        if settings.async_settle_shadow_workspace_ids:
            from trusted_router.services.async_settle_shadow import observe_entry
            return await observe_entry(request, body, settings, background_tasks,
                lambda: run_in_threadpool(_settle_gateway_authorization, body, success=False,
                    settings=settings, background_tasks=background_tasks, _shadow_request=request,
                    _boot_auth=boot_auth), kind="refund")
        return await run_in_threadpool(
            _settle_gateway_authorization,
            body,
            success=False,
            settings=settings,
            background_tasks=background_tasks,
            _boot_auth=boot_auth,
        )
    except AuthorizationDataError as broken:
        raise unreadable(broken) from broken


async def _terminal_boot_auth_input(request: Request) -> tuple[Request, bytes]:
    try:
        raw_body = await request.body()
    except RuntimeError:
        # Direct unit callers may construct a Request without an ASGI receive
        # channel. Real routed requests always provide the exact cached bytes.
        raw_body = b""
    return request, raw_body


async def heartbeat_gateway(
    request: Request,
    body: GatewayHeartbeatRequest,
    settings: Settings,
) -> dict[str, Any]:
    require_internal_gateway(request, settings)
    with shape_counts.heartbeat_compared(on=settings.fastpath_heartbeat_rules) as compared:
        if not settings.stage_d_heartbeat_enabled:
            compared.came_to("not_taken")
            shape_counts.heartbeat_not_taken("disabled")
            raise api_error(
                503,
                "Stage D heartbeats are disabled",
                ErrorType.SERVICE_UNAVAILABLE,
                headers={"Retry-After": "1"},
            )
        raw_body = await request.body()
        from trusted_router.services.async_settle_handler import unreadable

        try:
            return await run_in_threadpool(
                _heartbeat_gateway_sync,
                request,
                body,
                settings,
                raw_body,
                compared,
            )
        except AuthorizationDataError as broken:
            raise unreadable(broken) from broken


@spanner_rpc_budget(_BILLING_PATH_SPANNER_BUDGET_SECONDS)
def _heartbeat_gateway_sync(
    request: Request,
    body: GatewayHeartbeatRequest,
    settings: Settings,
    raw_body: bytes,
    compared: shape_counts.Compared,
) -> dict[str, Any]:
    require_internal_gateway(request, settings)
    send_refusal_header = settings.fastpath_marked_heartbeats
    authorization = STORE.get_gateway_authorization(body.authorization_id)

    def not_taken(refusal: Exception) -> Exception:
        """The refusal of a heartbeat before its row's transaction: not compared."""
        compared.came_to("not_taken")
        return refusal

    if authorization is None:
        raise not_taken(
            _heartbeat_rejection("unknown_authorization", send_refusal_header=send_refusal_header)
        )
    if authorization.fastpath_envelope is None:
        # No owner has it, so whatever becomes of it is nothing to compare.
        compared.came_to("not_leased")
    if not _gateway_boot_auth_accepted(request, authorization, raw_body):
        raise not_taken(
            _heartbeat_rejection("boot_not_accepted", send_refusal_header=send_refusal_header)
        )
    typed_store = typed_billing_store(STORE)
    heartbeat = getattr(typed_store, "heartbeat_gateway_typed", None)
    if (
        typed_store is None
        or getattr(typed_store, "request_record_write_mode", "legacy") != "typed"
        or not callable(heartbeat)
    ):
        raise not_taken(
            _heartbeat_rejection("out_of_cohort", send_refusal_header=send_refusal_header)
        )
    try:
        started_at = dt.datetime.fromtimestamp(body.started_at_ms / 1000, tz=dt.UTC)
    except (OverflowError, OSError, ValueError) as exc:
        shape_counts.heartbeat_not_taken("bad_started_at")
        raise not_taken(
            api_error(
                400,
                "started_at_ms is invalid",
                ErrorType.BAD_REQUEST,
                headers=_heartbeat_refusal_headers("python", send_refusal_header=send_refusal_header),
            )
        ) from exc
    counts = body.usage.canonical_counts()
    if authorization.fastpath_envelope is not None and not _fastpath.counts_fit(counts):
        shape_counts.heartbeat_not_taken("bad_usage")
        raise not_taken(
            api_error(
                400,
                "usage is too large",
                ErrorType.BAD_REQUEST,
                headers=_heartbeat_refusal_headers("python", send_refusal_header=send_refusal_header),
            )
        )
    canonical_body = json.dumps(
        body.model_dump(exclude_none=True),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    if fastpath_marks.marks_heartbeats(authorization.lease_mark):
        # A second-marked stream's heartbeats live in the lease (section 5.2,
        # step 12): skip the row transaction, run Python's pure checks, and ask
        # the owner directly. Only an actual owner verdict counts as
        # heartbeat_marked; a Python refusal before asking the owner ends as
        # not_asked so pure-check refusals never pass a size count.
        pure_result = evaluate_heartbeat_pure(
            authorization,
            seq=body.seq,
            selected_endpoint_id=body.selected_endpoint_id,
            usage=counts,
            stream=body.stream,
        )
        if not pure_result.accepted or pure_result.running_micro is None or pure_result.cap_micro is None:
            from trusted_router.services import fastpath_heartbeat

            fastpath_heartbeat.ended(compared, "not_asked", authorization.id, seq=int(body.seq))
            raise _heartbeat_rejection(
                str(pure_result.reason), send_refusal_header=send_refusal_header
            )
        running_micro = int(pure_result.running_micro)
        cap_micro = int(pure_result.cap_micro)
        expires_at_ms, replay = _forward_leased_heartbeat(
            authorization,
            body,
            settings,
            pure_result,
            canonical_body=canonical_body,
            counts=counts,
            running=min(running_micro, cap_micro),
            compared=compared,
            owner_enforced=True,
            trace_id=_cloud_trace_id(request),
        )
        shape_counts.heartbeat_accepted(leased=True, replay=replay)
        return {
            "accepted": True,
            "seq": int(body.seq),
            "expires_at_ms": expires_at_ms,
            "cap_micro": cap_micro,
            "running_micro": running_micro,
        }
    held_back_hour = fastpath_marks.heartbeat_held_back_hour(settings, authorization)
    if held_back_hour is not None:
        compared.mark_held_back(held_back_hour)
    result = heartbeat(
        authorization_id=body.authorization_id,
        seq=body.seq,
        started_at=started_at,
        selected_endpoint_id=body.selected_endpoint_id,
        usage=counts,
        heartbeat_hash=hashlib.sha256(canonical_body).hexdigest(),
        stream=body.stream,
        grace_seconds=settings.heartbeat_grace_seconds,
    )
    if not result.accepted:
        if settings.fastpath_heartbeat_rules and authorization.fastpath_envelope is not None:
            _check_leased_heartbeat(
                authorization, body, settings, result, canonical_body=canonical_body, counts=counts, compared=compared,
            )
        raise _heartbeat_rejection(str(result.reason), send_refusal_header=send_refusal_header)
    expires_at_ms = int(result.expires_at_ms)
    if authorization.fastpath_envelope is not None:
        # A leased stream (docs/design/fast-admission-streams.md section
        # 4.1): the row's transaction above ran unchanged; the heartbeat now
        # goes to the lease's owner, whose deadline the answer carries.
        expires_at_ms, _owner_replay = _forward_leased_heartbeat(
            authorization,
            body,
            settings,
            result,
            canonical_body=canonical_body,
            counts=counts,
            # The owner refuses a running charge above the hold's ceiling,
            # the cap (fastpath owner runningBound), and reaps at most the
            # cap. The row's transaction lets a prompt above its estimate
            # raise the cap by that excess (storage_gcp_stage_d.
            # stage_d_ceiling_microdollars); the owner, which never sees the
            # prompt, takes the charge clamped to the cap, which is what its
            # reap would charge either way.
            running=min(int(result.running_micro), int(result.cap_micro)),
            compared=compared,
            trace_id=_cloud_trace_id(request),
        )
    shape_counts.heartbeat_accepted(
        leased=authorization.fastpath_envelope is not None, replay=bool(result.replay),
    )
    return {
        "accepted": True,
        "seq": int(result.seq),
        "expires_at_ms": expires_at_ms,
        "cap_micro": int(result.cap_micro),
        "running_micro": int(result.running_micro),
    }


def _check_leased_heartbeat(
    authorization: GatewayAuthorization,
    body: GatewayHeartbeatRequest,
    settings: Settings,
    result: HeartbeatResult,
    *,
    canonical_body: bytes,
    counts: dict[str, int],
    compared: shape_counts.Compared,
) -> None:
    """Ask the lease's owner what it would say of a heartbeat that the row has
    refused, if by a rule that is the owner's too, and count how that compares.
    The row's refusal is the answer, whatever becomes of this."""
    from trusted_router.services import fastpath_heartbeat

    if not result.owner_rule:
        fastpath_heartbeat.ended(compared, "not_asked", authorization.id, seq=int(body.seq))
        return
    answer: _fastpath.HeartbeatAnswer | None = None
    try:
        answer = fastpath_heartbeat.check(
            _fastpath_checks(settings),
            authorization,
            seq=int(body.seq),
            digest=fastpath_heartbeat.heartbeat_digest(canonical_body),
            counts=counts,
            selected_endpoint_id=body.selected_endpoint_id,
        )
    except Exception as exc:  # noqa: BLE001
        fastpath_heartbeat.say(
            logging.WARNING,
            "fastpath heartbeat check failed authorization_id=%s seq=%d error=%s",
            _log_value(authorization.id), int(body.seq), type(exc).__name__,
        )
    fastpath_heartbeat.record_owner_rules(
        compared, authorization.id, seq=int(body.seq), result=result, answer=answer, counts=counts,
    )


def _forward_leased_heartbeat(
    authorization: GatewayAuthorization,
    body: GatewayHeartbeatRequest,
    settings: Settings,
    result: HeartbeatResult,
    *,
    canonical_body: bytes,
    counts: dict[str, int],
    running: int,
    compared: shape_counts.Compared,
    owner_enforced: bool = False,
    trace_id: str = "-",
) -> tuple[int, bool]:
    """The owner's answer to a leased heartbeat today's transaction or pure
    checks accepted: its deadline in epoch milliseconds and whether the owner
    reported a replay, else today's rejection, else 503 with Retry-After as the
    heartbeat kill switch answers, which the enclave retries within its budget
    and then stops the stream. A front door's `retry` is sent once more within
    the same front door budget before it is a 503 (FrontDoorClient.heartbeat);
    a 503 for a `retry` to both is marked with _log_heartbeat_owner_retry under
    the request's trace_id."""
    from trusted_router.services import fastpath_heartbeat

    forwarded = fastpath_heartbeat.forward(
        _fastpath_front_door(settings),
        authorization,
        seq=int(body.seq),
        digest=fastpath_heartbeat.heartbeat_digest(canonical_body),
        counts=counts,
        running=running,
        selected_endpoint_id=body.selected_endpoint_id,
        send_fields=owner_enforced or settings.fastpath_heartbeat_fields,
        tell=owner_enforced or settings.fastpath_heartbeat_rules,
        owner_enforced=owner_enforced,
    )
    if not owner_enforced and settings.fastpath_heartbeat_rules:
        fastpath_heartbeat.record_owner_rules(
            compared, authorization.id, seq=int(body.seq), result=result, answer=forwarded.answer, counts=counts,
        )
    req_seq = int(body.seq)
    if forwarded.deadline is not None:
        if owner_enforced:
            answer = forwarded.answer
            hold = answer.hold if answer is not None else None
            # Second-marked requests always send counts, endpoint, and Tell.
            # Validate the accepted snapshot and prior sequence against the
            # request (fastpath/internal/owner/requests.go) without changing
            # the client response.
            if (
                answer is not None
                and hold is not None
                and hold.rule is None
                and (0 if req_seq == 1 else 1) <= hold.before <= req_seq
                and hold.counts == counts
                and hold.endpoint == body.selected_endpoint_id
            ):
                compared.came_to("heartbeat_marked")
            elif compared.came_to("differs"):
                fastpath_heartbeat.say(
                    logging.ERROR,
                    "fastpath.heartbeat_rules_differ authorization_id=%s seq=%d "
                    "row_before=marked owner_before=%s row=marked owner=%s",
                    authorization.id,
                    req_seq,
                    hold.before if hold is not None else "unsaid",
                    answer.status if answer is not None else "none",
                )
        return fastpath_heartbeat.epoch_millis(forwarded.deadline), forwarded.replay
    if forwarded.reason is not None:
        if owner_enforced:
            # Classify second-marked rejections by the underlying front-door
            # status under section 8: only owner verdicts on an open hold with
            # a possible prior sequence and no snapshot fields earn
            # heartbeat_marked; decided and deadline_passed are counted apart;
            # invalid and impossible refusals are differs.
            answer = forwarded.answer
            status = answer.status if answer is not None else None
            hold = answer.hold if answer is not None else None
            valid_refusal = (
                hold is not None
                and hold.counts is None
                and hold.endpoint is None
                and (
                    (status == _fastpath.STALE and hold.rule == "stale_seq" and hold.before >= max(1, req_seq))
                    or (
                        status == _fastpath.REJECTED
                        and hold.rule == "endpoint_mismatch"
                        and req_seq > 1
                        and hold.before < req_seq
                    )
                    or (
                        status == _fastpath.REJECTED
                        and hold.rule == "usage_regression"
                        and 1 <= hold.before < req_seq
                    )
                )
            )
            if valid_refusal:
                compared.came_to("heartbeat_marked")
            elif status == _fastpath.DECIDED:
                fastpath_heartbeat.ended(compared, "decided", authorization.id, seq=req_seq)
            elif status == _fastpath.DEADLINE_PASSED:
                fastpath_heartbeat.ended(compared, "no_verdict", authorization.id, seq=req_seq)
            elif status in {_fastpath.INVALID, _fastpath.STALE, _fastpath.REJECTED}:
                if compared.came_to("differs"):
                    fastpath_heartbeat.say(
                        logging.ERROR,
                        "fastpath.heartbeat_rules_differ authorization_id=%s seq=%d "
                        "row_before=marked owner_before=%s row=marked owner=%s",
                        authorization.id,
                        req_seq,
                        hold.before if hold is not None else "unsaid",
                        hold.rule if hold is not None and hold.rule is not None else status,
                    )
            else:
                fastpath_heartbeat.ended(compared, "no_verdict", authorization.id, seq=req_seq)
        raise _heartbeat_rejection(
            forwarded.reason,
            by="owner",
            send_refusal_header=settings.fastpath_marked_heartbeats,
        )
    if owner_enforced:
        fastpath_heartbeat.ended(compared, "no_verdict", authorization.id, seq=int(body.seq))
    # fastpath_heartbeat.forward logged why the owner did not answer; the
    # enclave retries this 503 within its budget. It is not a Sentry error.
    if forwarded.owner_retry:
        _log_heartbeat_owner_retry(authorization.id, seq=int(body.seq), trace_id=trace_id)
    shape_counts.heartbeat_owner_unavailable()
    raise expected_api_error(
        503,
        "Stage D heartbeat owner unavailable; retry",
        ErrorType.SERVICE_UNAVAILABLE,
        headers={"Retry-After": "1"},
    )


def _log_heartbeat_owner_retry(authorization_id: str, *, seq: int, trace_id: str = "-") -> None:
    """The mark of the owner-retry heartbeat 503: a leased stream's heartbeat
    that today's transaction accepted, and whose front door answered `retry`
    to the send and to its resend (fastpath_heartbeat.Forwarded.owner_retry).
    The lease's owner did not take it: unreached, past its cutoff, its lease
    not yet adopted, or its record not acknowledged within the owner wait
    (2026-12-05: a settle-log acknowledgement of about 1.3 s, past the resend
    too, rolled a healthy control-plane revision back). That is the owner's
    state, not the request's content: an owner refuses a heartbeat whose
    content it cannot take as `rejected` or `stale`, a 409, before it can
    answer `retry`. A `retry` with no resend is not marked. The enclave
    retries the 503 with the same bytes, which the owner takes as a replay.

    The answer is the route's 503 with Retry-After, unchanged, and the
    request log records only status and URL, so this line is what tells it
    from the heartbeat 503s a revision can cause itself (no front door
    client, no front door answering in the budget, a budget too short for
    the resend, a basis that failed, the kill switch): the billing 5xx
    deploy gate pairs it with the request log by trace_id, and excuses at
    most a few per rollout (scripts/deploy/billing_5xx_lease_headroom.py). Its prefix,
    "INFO <logger> billing.heartbeat_owner_retry ", and "trace=<id>" are
    read there, so a change to either is a change to the gate. It carries no
    key, amount or model."""
    logger.info(
        "billing.heartbeat_owner_retry authorization_id=%s seq=%d trace=%s",
        _log_value(authorization_id), seq, _log_value(trace_id),
    )


def _gateway_boot_auth_accepted(
    request: Request,
    authorization: GatewayAuthorization,
    exact_body_bytes: bytes,
) -> bool:
    headers = request.headers.getlist("X-TR-Boot-Auth")
    boot_auth = parse_boot_auth_header(headers[0]) if len(headers) == 1 else None
    if boot_auth is None:
        return False
    if not authorization.stage_d_boot_kid or boot_auth.kid != authorization.stage_d_boot_kid:
        return False
    boot = STORE.get_gateway_boot(boot_auth.kid)
    return verify_boot_auth(
        boot=boot,
        auth=boot_auth,
        method=request.method,
        path=request.url.path,
        exact_body_bytes=exact_body_bytes,
        # Heartbeats identify the already-authorized request rather than
        # carrying a customer lookup hash. Equality preserves authorize's
        # verifier contract; the signature binds the authorization id and the
        # exact body bytes.
        signed_lookup_hash="",
        resolved_lookup_hash="",
        # The authorization-time kid is immutable. Membership in the live set
        # is intentionally not re-applied to an in-flight stream.
        accepted_image_digests=({boot.image_digest} if boot is not None else frozenset()),
    )


def _terminal_boot_auth_outcome(
    boot_auth: tuple[Request, bytes] | None,
    authorization: GatewayAuthorization,
    *,
    kind: str,
) -> str:
    """E4 R3 (durable-settle-outbox §9.2): ``X-TR-Boot-Auth`` on a terminal.

    The outbox sweeper replays a frozen settle or refund signed by the
    AUTHORIZING boot (``kid`` == ``authorization.stage_d_boot_kid``); the
    sender need not be that boot. Absent header: the unsigned behaviour, as
    every enclave sends terminals today. Authorization without a boot kid:
    the header is ignored, not refused (settles were never signed before
    #595). A present header that fails the heartbeat verifier, or names
    another kid, is refused before any disposition read or money write, so
    the retry with a correct header settles exactly once.
    """
    if boot_auth is None:
        return "absent"
    request, raw_body = boot_auth
    headers = request.headers.getlist("X-TR-Boot-Auth")
    if not headers:
        return "absent"
    presented = parse_boot_auth_header(headers[0]) if len(headers) == 1 else None
    presented_kid = presented.kid if presented is not None else "-"
    if not authorization.stage_d_boot_kid:
        logger.info(
            "gateway.terminal_boot_auth_ignored authorization_id=%s kind=%s kid=%s "
            "reason=no_boot_kid",
            _log_value(authorization.id),
            kind,
            _log_value(presented_kid),
        )
        return "ignored_no_boot_kid"
    if _gateway_boot_auth_accepted(request, authorization, raw_body):
        return "verified"
    logger.warning(
        "gateway.terminal_boot_auth_refused authorization_id=%s kind=%s kid=%s "
        "authorizing_kid=%s",
        _log_value(authorization.id),
        kind,
        _log_value(presented_kid),
        _log_value(authorization.stage_d_boot_kid),
    )
    raise api_error(
        401,
        "Gateway boot was not accepted",
        ErrorType.UNAUTHORIZED,
        extra={"reason": "boot_not_accepted"},
    )


async def gateway_authorization_disposition(
    request: Request,
    authorization_id: str,
    settings: Settings,
) -> dict[str, Any]:
    require_internal_gateway(request, settings)
    raw_body = await request.body()
    return await run_in_threadpool(
        _gateway_authorization_disposition_sync,
        request,
        authorization_id,
        settings,
        raw_body,
    )


@spanner_rpc_budget(_BILLING_PATH_SPANNER_BUDGET_SECONDS)
def _gateway_authorization_disposition_sync(
    request: Request,
    authorization_id: str,
    settings: Settings,
    raw_body: bytes,
) -> dict[str, Any]:
    from trusted_router.services import fastpath_marked
    from trusted_router.services.async_settle_handler import unreadable

    require_internal_gateway(request, settings)
    try:
        authorization = STORE.get_gateway_authorization(authorization_id)
    except AuthorizationDataError as broken:
        raise unreadable(broken) from broken
    if authorization is None:
        raise api_error(404, "Gateway authorization not found", ErrorType.NOT_FOUND)
    if not _gateway_boot_auth_accepted(request, authorization, raw_body):
        raise api_error(401, "Gateway boot was not accepted", ErrorType.UNAUTHORIZED)
    told = fastpath_marked.as_decided(_fastpath_front_door(settings), authorization)
    return {
        "data": {
            "authorization_id": authorization.id,
            "disposition": _current_disposition(told),
        }
    }


async def gateway_authorization_by_gateway_request_id(
    request: Request,
    gateway_request_id: str,
    settings: Settings,
) -> JSONResponse:
    # This evidence read uses the same internal-gateway bearer credential as
    # the disposition route. It intentionally does not require a boot
    # signature: the post-stream pipeline and synthetic gate are the callers.
    require_internal_gateway(request, settings)
    return await run_in_threadpool(
        _gateway_authorization_by_gateway_request_id_sync,
        request,
        gateway_request_id,
        settings,
    )


@spanner_rpc_budget(_BILLING_PATH_SPANNER_BUDGET_SECONDS)
def _gateway_authorization_by_gateway_request_id_sync(
    request: Request,
    gateway_request_id: str,
    settings: Settings,
) -> JSONResponse:
    from trusted_router.services.async_settle_handler import unreadable

    require_internal_gateway(request, settings)
    if parse_gateway_request_id(gateway_request_id) is None:
        raise api_error(
            400,
            "gateway request id must be rlog_ followed by 32 lowercase hex characters",
            ErrorType.BAD_REQUEST,
        )
    try:
        authorization = STORE.get_gateway_authorization_by_gateway_request_id(
            gateway_request_id
        )
    except AmbiguousGatewayRequestId:
        raise api_error(
            409,
            "Multiple authorizations share this trace; look up an authorization ID instead",
            "ambiguous_gateway_request_id",
        ) from None
    except AuthorizationDataError as broken:
        raise unreadable(broken) from broken
    if authorization is None:
        return JSONResponse(
            {
                "error": {
                    "type": "not_found",
                    "message": "unknown gateway request id",
                }
            },
            status_code=404,
        )
    heartbeats_lag = fastpath_marks.marks_heartbeats(authorization.lease_mark)
    data: dict[str, Any] = {
        "authorization_id": authorization.id,
        "gateway_request_id": authorization.gateway_request_id,
        "workspace_id": authorization.workspace_id,
        "authorization_kind": _gateway_authorization_kind(authorization),
        "settled": bool(authorization.settled),
        "disposition": _gateway_evidence_disposition(authorization),
        "stage_d_boot_kid": authorization.stage_d_boot_kid,
        "heartbeat_seq": (
            None
            if heartbeats_lag
            else (
                int(authorization.heartbeat_seq)
                if authorization.heartbeat_seq is not None
                else None
            )
        ),
    }
    if heartbeats_lag:
        data["heartbeats_lag"] = True
    return JSONResponse({"data": data})


HEARTBEAT_REFUSAL_BY_HEADER = "X-TR-Heartbeat-Refusal-By"


def _heartbeat_refusal_headers(by: str, *, send_refusal_header: bool) -> dict[str, str] | None:
    if not send_refusal_header:
        return None
    return {HEARTBEAT_REFUSAL_BY_HEADER: by}


def _heartbeat_rejection(
    reason: str, *, by: str = "python", send_refusal_header: bool = False,
) -> Exception:
    """The refusal to raise, counted by who refused and why (step 1 of
    docs/design/fast-admission-terminals.md): Python, by the route's checks
    or the row's transaction, or the lease's owner."""
    shape_counts.heartbeat_refused(reason, by=by)
    code = 404 if reason == "unknown_authorization" else 401 if reason == "boot_not_accepted" else 409
    return api_error(
        code,
        "Gateway heartbeat rejected",
        ErrorType.HEARTBEAT_REJECTED,
        headers=_heartbeat_refusal_headers(by, send_refusal_header=send_refusal_header),
        extra={"reason": reason},
    )


@spanner_rpc_budget(_BILLING_PATH_SPANNER_BUDGET_SECONDS)
@timed_gateway_sync
def _authorize_gateway_sync(
    request: Request,
    body: GatewayAuthorizeRequest,
    settings: Settings,
    raw_body: bytes = b"",
) -> dict[str, Any]:
    boot_auth_headers = request.headers.getlist("X-TR-Boot-Auth")
    boot_auth = (
        parse_boot_auth_header(boot_auth_headers[0]) if len(boot_auth_headers) == 1 else None
    )
    # The boot context carries the attested enclave's per-request signature
    # verdict from this wrapper into the implementation; Stage D cohort
    # admission reads it and nothing else does.
    boot_context: dict[str, Any] = {
        "raw_body": raw_body,
        "boot_auth": boot_auth,
        "boot_verified": False,
        "heartbeat_declared": False,
        # E4 R2: what the boot declared at registration. The idempotency
        # key source classifier reads the first; nothing reads the second yet.
        "idempotency_key_source_declared": False,
        "settle_outbox_declared": False,
        "image_digest": "",
    }
    return _authorize_gateway_sync_impl(request, body, settings, boot_context)


def _starter_session_gate(
    request: Request,
    workspace: Any,
    session_id: str | None,
    settings: Settings,
    *,
    has_existing_authorization: Callable[[], bool],
) -> starter_session_gate.GateDecision:
    """402 when another never-funded workspace already ran this client session.

    A retry of an authorization this workspace already holds is never refused:
    its response may have been lost, and the reservation already exists.
    """
    decision = starter_session_gate.check(
        STORE,
        workspace,
        session_id,
        now=dt.datetime.now(dt.UTC),
        starter_credit_microdollars=settings.signup_trial_credit_microdollars,
    )
    if decision.holder is None:
        return decision
    try:
        # Under the gate's own short deadline: billing keeps its budget.
        if starter_session_gate.bounded(has_existing_authorization):
            return starter_session_gate.EXEMPT
    except Exception:  # noqa: BLE001 - fail open: this may be a retry of an admitted request
        logger.warning("billing.starter_session_replay_check_failed workspace_id=%s", _log_value(workspace.id))
        return starter_session_gate.EXEMPT
    logger.warning(
        "billing.starter_session_reused workspace_id=%s holder_workspace_id=%s request_id=%s",
        _log_value(workspace.id), _log_value(decision.holder),
        _log_value(getattr(request.state, "request_id", None)),
    )
    raise api_error(402, starter_session_gate.REFUSAL_MESSAGE, ErrorType.STARTER_CREDIT_SESSION_REUSED)


def _authorize_gateway_sync_impl(
    request: Request,
    body: GatewayAuthorizeRequest,
    settings: Settings,
    boot_context: dict[str, Any],
) -> dict[str, Any]:
    """Core gateway-authorize logic, extracted from the route closure so it is a
    named, directly unit-testable function (#40). The registered route handler is
    a thin wrapper; behavior is byte-identical to the prior inline handler."""
    require_internal_gateway(request, settings)
    video_allowed_providers = _video_allowed_providers_header(request, body.route_type, validate_catalog=False)
    if body.video_resolution is not None and (
        body.route_type != "videos" or body.video_resolution not in {"480p", "720p", "1080p"}
    ):
        raise api_error(400, "video_resolution requires route_type videos and 480p, 720p, or 1080p", ErrorType.BAD_REQUEST)
    # key_lookup_ms covers the single folded auth snapshot: key, workspace, the
    # workspace's BYOK range and the boot row (#1428).
    gateway_timing_phase("key_lookup_ms")
    boot_auth = cast(BootAuthHeader | None, boot_context["boot_auth"])
    api_key, metadata, folded_byok, auth_context = _gateway_authorize_metadata(
        body, boot_kid=boot_auth.kid if boot_auth is not None else None,
    )
    if settings.speculative_provider_shadow_enabled:
        from trusted_router.services import speculation_shadow
        with speculation_shadow.isolate("resolved"):
            speculation_shadow.resolved(api_key, body.invocation_nonce)
    if api_key is None or api_key.disabled or is_api_key_expired(api_key.expires_at):
        if settings.speculative_provider_shadow_enabled and api_key is not None:
            with speculation_shadow.isolate("reason"):
                speculation_shadow.reason("key_disabled" if api_key.disabled else "key_expired")
        raise api_error(401, "Invalid API key", ErrorType.INVALID_API_KEY)
    _assert_gateway_key_scope(api_key)
    # Trusted key metadata, not the caller's workspace header or request body.
    # Preserve attribution if a later boot/workspace read fails before reserve.
    request.state.billing_workspace_id = api_key.workspace_id
    if boot_auth is not None:
        if auth_context is not None and auth_context.boot_record_loaded:
            raw_boot = auth_context.boot_record_body
            boot = decode_auth_record(raw_boot, GatewayBoot) if raw_boot is not None else None
        else:
            boot = STORE.get_gateway_boot(boot_auth.kid)
        accepted_image_digests = _stage_d_accepted_image_digests(request, settings)
        boot_context["boot_verified"] = verify_boot_auth(
            boot=boot,
            auth=boot_auth,
            method=request.method,
            path=request.url.path,
            exact_body_bytes=cast(bytes, boot_context["raw_body"]),
            signed_lookup_hash=body.api_key_lookup_hash,
            resolved_lookup_hash=api_key.lookup_hash,
            accepted_image_digests=accepted_image_digests,
        )
        boot_context["heartbeat_declared"] = bool(
            boot is not None and boot.declares_usage_heartbeat
        )
        boot_context["idempotency_key_source_declared"] = bool(
            boot is not None and boot.declares_idempotency_key_source
        )
        boot_context["settle_outbox_declared"] = bool(
            boot is not None and boot.declares_settle_outbox
        )
        boot_context["image_digest"] = boot.image_digest if boot is not None else ""
        # Over the path as the server decoded it, which is what the edge
        # signs over too; request.url.path is that path after URL parsing
        # (control characters removed, a '?' or '#' it contains ending it).
        edge_signed = verify_boot_signature(
            boot=boot,
            auth=boot_auth,
            method=request.method,
            path=str(request.scope.get("path", request.url.path)),
            exact_body_bytes=cast(bytes, boot_context["raw_body"]),
        )
    else:
        edge_signed = False
    # Compared whatever the header parsed to: a header the edge verified and
    # this route could not read (repeated, malformed) is a disagreement too.
    _compare_edge_boot_verdict(request, boot_auth.kid if boot_auth is not None else "", edge_signed)
    if settings.speculative_provider_shadow_enabled:
        with speculation_shadow.isolate("boot_verified"):
            speculation_shadow.boot_verified(boot_context["boot_verified"], boot_auth.kid if boot_auth is not None else "")
    workspace = metadata.workspace if metadata is not None else STORE.get_workspace(api_key.workspace_id)
    gateway_timing_phase("routing_ms")
    if workspace is None or workspace.id != api_key.workspace_id:
        raise api_error(403, "Workspace is unavailable", ErrorType.FORBIDDEN)
    if workspace_billing_paused(workspace):
        if settings.speculative_provider_shadow_enabled:
            with speculation_shadow.isolate("reason"):
                speculation_shadow.reason("billing_paused")
        # Keep tenant attribution in the rendered message because Cloud Run's
        # stderr collector does not preserve arbitrary LogRecord extras. This
        # is billing metadata only: never include the raw key, body, or content.
        logger.warning(
            "billing.authorize_workspace_paused workspace_id=%s request_id=%s",
            workspace.id,
            getattr(request.state, "request_id", None),
        )
    assert_workspace_billing_active(workspace)
    # The synthetic monitor funds itself: a monthly idempotent grant applied
    # on its own authorize path, so a dry monitor self-heals on the next
    # probe instead of failing 402 for days (invisible availability loss —
    # the deep probes stop proving anything). One set-lookup for monitor
    # traffic, zero cost for everyone else.
    monitor_hash = monitor_lookup_hash(settings)
    is_monitor_request = (
        monitor_hash is not None and body.api_key_lookup_hash == monitor_hash
    )
    if is_monitor_request:
        ensure_monitor_funding(STORE, settings, workspace.id)
    try:
        request_tags = validate_tags(body.tags)
        effective_tags = merge_tags(api_key.tags, body.tags)
    except InvalidTags as exc:
        raise api_error(400, str(exc), ErrorType.INVALID_TAGS) from exc
    if is_monitor_request:
        # The dedicated key is the server-owned source of truth. Media
        # requests intentionally expose a smaller public schema than chat and
        # cannot carry metadata.trustedrouter_synthetic themselves.
        effective_tags = {**effective_tags, "purpose": "synthetic_monitoring"}
    body_dict, attribution = _gateway_authorize_body(body)
    _require_monitor_model_key(body_dict, api_key.lookup_hash, settings)
    requested_model_id = body.model
    key_low_cost_only = low_cost_only(api_key)
    control_origin = request_control_origin(request, settings) if key_low_cost_only else None
    if key_low_cost_only:
        if body.route_type not in LOW_COST_ALLOWED_ROUTE_TYPES:
            raise low_cost_scope_error(requested_model_id, control_origin=control_origin)
        if body.additional_cost_reservation_microdollars:
            raise low_cost_scope_error(requested_model_id, control_origin=control_origin)
    reject_retired_models(requested_model_id, *(body.models or []))
    # Older enclaves could send a catalog base model plus a creator identity.
    # Refuse that representation too, before replay or any billing hold.
    if any(body_dict.get(field) is not None for field in (
        "custom_model_id", "custom_model_revision",
        "user_provided_model_id", "user_provided_model_revision",
    )):
        raise api_error(
            410, "Custom models and user-provided models have been retired. Choose a catalog model.",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    # Only catalog video requests defer live preparation for early replay.
    # Classify the request string, never mutable model/catalog state.
    catalog_video_request = body.route_type == "videos"
    route_model_id = str(body_dict.get("model") or body.model)
    native_retention_allowed = False
    def prepare_model() -> None:
        # Every guard below keys on the model id as a STRING, and routing rewrites
        # that string before it resolves a model (variant suffix, alias, dated
        # snapshot). `trev-1.0:nitro` and `trev-1.0-2026-09-19` therefore matched no
        # guard and routed as the model anyway: no decide-only rule, no host chain,
        # and a response naming the backing model. A pinned model is accepted under
        # its exact id only. Stated as "routing resolved it from something else",
        # not as a list of spellings: the first version of this guard listed the
        # variant suffixes and missed the dated one.
        for raw_model_id in (requested_model_id, *(body.models or [])):
            catalog_id = canonical_model_id(raw_model_id)
            if catalog_id == raw_model_id:
                continue
            catalog_model = MODELS.get(catalog_id)
            if catalog_id in PRIVATE_PROXY_MODEL_TARGETS or catalog_id == POLYPHEMUS_MODEL_ID or (
                catalog_model is not None and catalog_model.supports_decide
            ):
                raise api_error(
                    400,
                    f"{catalog_id} must be requested by its exact id, "
                    "without a routing variant or dated suffix",
                    ErrorType.BAD_REQUEST,
                )
        # With fallbacks disabled the gateway checks the authorized model
        # against the request's own spelling on the chat and Responses routes,
        # and it does not know a native id there. Refuse it here, before any
        # hold, instead of authorizing a request the gateway then fails. The
        # Messages route does not run that check.
        if body.route_type != "messages":
            native_target = native_model_id_target(requested_model_id)
            if native_target is not None and not resolved_route_preferences(
                body_dict, settings
            ).allow_fallbacks:
                raise api_error(
                    400,
                    f"With fallbacks disabled, request {native_target} by its catalog id",
                    ErrorType.BAD_REQUEST,
                )
        if body.models and any(
            canonical_model_id(model_id) == POLYPHEMUS_MODEL_ID
            for model_id in (requested_model_id, *body.models)
        ):
            raise api_error(400, "Polyphemus cannot be used with models fallback arrays", ErrorType.BAD_REQUEST)
        private_proxy_ids = {
            model_id
            for model_id in (requested_model_id, *(body.models or []))
            if model_id in PRIVATE_PROXY_MODEL_TARGETS
        }
        if private_proxy_ids and body.models:
            raise api_error(
                400,
                "Private proxy models cannot be combined with models fallback arrays",
                ErrorType.BAD_REQUEST,
            )

    # Preserve validation order for non-video requests.
    if not catalog_video_request:
        prepare_model()
    presented_idempotency_key = _gateway_idempotency_key(request, body)
    _observe_idempotency_key_source(request, body, presented_idempotency_key, boot_context)
    request_idempotency_key = presented_idempotency_key or str(uuid.uuid4())
    _require_native_batch_route_binding(body.route_type, request_idempotency_key)
    partner_mode = _partner_billing_mode_or_error(
        requested_model_id=requested_model_id,
        route_type=body.route_type,
        idempotency_key=request_idempotency_key,
    )
    if body.rampart_applied and (
        body.route_type not in {"chat.completions", "responses", "messages"} or partner_mode is not None
    ):
        raise api_error(400, "Rampart requires a direct inference route", ErrorType.BAD_REQUEST)

    def prepare_live_routing() -> None:
        nonlocal route_model_id, native_retention_allowed
        if catalog_video_request:
            prepare_model()
        if partner_mode is not None:
            _force_partner_credit_routes(body_dict)
        native_retention_allowed = _native_batch_request_allows_retention(body_dict, settings)
        # Embedding-only models can't go through the chat resolver (it
        # rejects supports_chat=False). Route them to the embeddings
        # resolver so the attested enclave can authorize + bill an
        # embeddings call exactly like a chat one.
        route_model_id = str(body_dict.get("model") or body.model)
        if route_model_id == POLYPHEMUS_MODEL_ID:
            if body.route_type != POLYPHEMUS_SELECT_ROUTE_TYPE:
                raise api_error(
                    400, "Polyphemus requires POST /v1/responses", ErrorType.MODEL_NOT_SUPPORTED
                )
            provider_options = body_dict.get("provider") or {}
            if isinstance(provider_options, dict) and provider_options.get("data_collection") == "deny":
                raise api_error(400, "Polyphemus does not support no-retention requests", ErrorType.BAD_REQUEST)
        elif body.route_type == POLYPHEMUS_SELECT_ROUTE_TYPE:
            raise api_error(400, "Invalid Polyphemus selection route", ErrorType.BAD_REQUEST)
        if body.additional_cost_reservation_microdollars and (
            _is_web_search_restricted_model(route_model_id, body_dict.get("models"))
            or _is_web_search_restricted_provider(body_dict.get("provider"))
        ):
            raise api_error(
                400,
                "web_search is not available for this privacy tier",
                ErrorType.BAD_REQUEST,
            )

    if not catalog_video_request:
        prepare_live_routing()
    region = choose_region(settings, body.region or None)
    require_rerank_route(body.route_type, (route_model_id, *(body.models or [])))
    is_video_request = body.route_type == "videos"
    is_image_request = body.route_type == "images"
    is_speech_request = body.route_type == "audio.speech"
    is_transcription_request = body.route_type == "audio.transcriptions"
    is_fetch_request = body.route_type == FETCH_ROUTE_TYPE
    is_design = body.route_type == design_billing.ROUTE
    if is_design:
        if settings.storage_backend not in {"memory", "spanner-clickhouse"}:
            raise api_error(400, "Design purchases are unavailable on this plane", ErrorType.MODEL_NOT_SUPPORTED)
        if (not design_billing.purchases_enabled() or body.model != design_billing.MODEL or body.models
            or not request_idempotency_key or not body.request_fingerprint or body.estimated_input_tokens
            or body.output_estimate != 1 or body.service_tier or body.inference_receipt or body.rampart_applied
            or body.additional_cost_reservation_microdollars):
            raise api_error(400, "Invalid native design purchase", ErrorType.BAD_REQUEST)
    elif any(canonical_model_id(name) == design_billing.MODEL for name in (route_model_id, *(body.models or []))):
        raise api_error(400, "Juice requires POST /v1/designs", ErrorType.MODEL_NOT_SUPPORTED)
    if is_fetch_request:
        if (
            body.model != FETCH_MODEL_ID or body.models
            or body.estimated_input_tokens != 0 or body.output_estimate != 1
            or body.service_tier or body.inference_receipt or not body.request_fingerprint
            or body.additional_cost_reservation_microdollars
        ):
            raise api_error(400, "Invalid Fetch authorization metadata", ErrorType.BAD_REQUEST)
    elif route_model_id == FETCH_MODEL_ID:
        raise api_error(400, "Fetch requires POST /v1/tools/fetch", ErrorType.MODEL_NOT_SUPPORTED)
    if is_transcription_request:
        if (
            body.model not in TRANSCRIPTION_MODELS or body.models
            or body.transcription_duration_ms is None
            or body.service_tier or body.inference_receipt or not body.request_fingerprint
            or body.additional_cost_reservation_microdollars
        ):
            raise api_error(400, "Invalid transcription authorization metadata", ErrorType.BAD_REQUEST)
        transcription_spec = TRANSCRIPTION_MODELS[body.model]
        expected_input = TRANSCRIPTION_MAX_INPUT_TOKENS if transcription_spec.token_billed else 0
        expected_output = TRANSCRIPTION_MAX_OUTPUT_TOKENS if transcription_spec.token_billed else 1
        if body.estimated_input_tokens != expected_input or body.output_estimate != expected_output:
            raise api_error(400, "Transcription requires its full usage limits reserved", ErrorType.BAD_REQUEST)
        if body.transcription_duration_ms > transcription_spec.max_duration_seconds * 1000:
            raise api_error(400, "Audio exceeds the duration limit for this model", ErrorType.BAD_REQUEST)
        transcription_quote = transcription_spec.quote(body.transcription_duration_ms)
    elif body.transcription_duration_ms is not None:
        raise api_error(400, "Audio duration requires the transcription endpoint", ErrorType.BAD_REQUEST)
    if is_speech_request:
        if (
            body.model not in SPEECH_MODELS or body.models
            or body.speech_input_characters is None
            or body.service_tier or body.inference_receipt
            or not body.request_fingerprint
        ):
            raise api_error(400, "Invalid speech authorization metadata", ErrorType.BAD_REQUEST)
        try:
            speech_spec = SPEECH_MODELS[body.model]
            speech_quote = speech_spec.quote(body.speech_input_characters, input_bytes=body.speech_input_bytes)
            if speech_spec.token_billed:
                if body.estimated_input_tokens != 8192 or body.output_estimate != 16384:
                    raise ValueError("Token-billed speech requires its full token limits reserved")
            elif body.estimated_input_tokens != 0:
                raise ValueError("Character-billed speech cannot include token usage")
        except ValueError as exc:
            raise api_error(400, str(exc), ErrorType.BAD_REQUEST) from exc
    elif body.speech_input_characters is not None or body.speech_input_bytes is not None:
        raise api_error(400, "Speech usage requires the speech endpoint", ErrorType.BAD_REQUEST)
    def prepare_fingerprint() -> tuple[dict[str, Any], str]:
        fingerprint_body = dict(body_dict)
        if is_video_request or is_image_request or is_speech_request or is_transcription_request:
            # Provider quotes can change between retries. The enclave supplies a
            # keyed content fingerprint, so media idempotency binds to the logical
            # request without storing content or coupling replay to a fresh quote.
            fingerprint_body.pop("additional_cost_reservation_microdollars", None)
        # Preserve the pre-tagging router's distinction between an absent tags
        # field and an explicitly supplied empty object. That lets an idempotent
        # retry carrying tags={} replay an authorization created before rollout.
        if body.tags is not None:
            fingerprint_body["tags"] = request_tags
        else:
            fingerprint_body.pop("tags", None)
        body_dict["tags"] = effective_tags
        request_fingerprint = _gateway_authorize_fingerprint(
            workspace_id=workspace.id,
            key_hash=api_key.hash,
            body=fingerprint_body,
            idempotency_key=request_idempotency_key,
        )
        return fingerprint_body, request_fingerprint

    if catalog_video_request:
        fingerprint_body, request_fingerprint = prepare_fingerprint()

    def _replay_response(
        existing_authorization: Any,
        fallback: list[tuple[Model, ModelEndpoint]] | None = None,
    ) -> dict[str, Any]:
        gateway_timing_phase("post_commit_ms")
        if existing_authorization.custom_model_id or existing_authorization.user_provided_model_id:
            raise api_error(
                410, "Custom models and user-provided models have been retired. Choose a catalog model.",
                ErrorType.MODEL_NOT_SUPPORTED,
            )
        if body.route_type == POLYPHEMUS_SELECT_ROUTE_TYPE:
            # The selector has no upstream idempotency contract. Never repeat
            # selection (including concurrent replays) on an existing hold.
            raise api_error(409, "Polyphemus request already admitted; use a new idempotency key for a new request", ErrorType.BAD_REQUEST)
        # A batch item can go on in another region than the one that its routes
        # were chosen for.
        moved_batch_item = existing_authorization.region != body.region and _batch_item_replay_matches(
            existing_authorization, workspace.id, api_key.hash,
            fingerprint_body, request_idempotency_key,
        )
        # Build the replay response from the STORED authorization (NOT current
        # routing), so a replay across catalog/pricing/BYOK drift advertises
        # the endpoint that was actually authorized (codex 3e route review #1).
        existing_candidates = _authorization_endpoint_candidates(
            existing_authorization,
            fallback or [],
            privacy_requirements=(
                frozenset() if catalog_video_request
                else _required_privacy_postures(effective_route_preferences)
            ),
            video_replay=catalog_video_request,
            measured_privacy_pool=not catalog_video_request and effective_route_preferences.measured_privacy_pool,
            input_modalities=(
                # Video replay uses its frozen execution envelope before live
                # routing preferences exist, just like its privacy decision.
                frozenset() if catalog_video_request
                else effective_route_preferences.input_modalities
            ),
            available=(
                functools.partial(available_from_gateway, body_region=body.region, region=region)
                if moved_batch_item else None
            ),
        )
        _workspace_origin_candidates(workspace, api_key, settings, existing_candidates, replay=True)
        if key_low_cost_only:
            if existing_authorization.additional_cost_reservation_microdollars:
                raise low_cost_scope_error(requested_model_id, control_origin=control_origin)
            replay_allowed = filter_low_cost_candidates(
                existing_candidates,
                at=dt.datetime.now(dt.UTC),
                service_tier=body.service_tier,
            )
            if not replay_allowed or len(replay_allowed) != len(existing_candidates):
                raise low_cost_scope_error(requested_model_id, control_origin=control_origin)
        byok_configs = _byok_configs_for_candidates(
            existing_candidates, workspace.id, folded_rows=folded_byok,
        )
        broadcast_destinations = [
            payload
            for destination in _broadcast_destinations_for_authorize(workspace.id)
            if (payload := gateway_destination_payload(destination)) is not None
        ]
        existing_model, existing_endpoint = existing_candidates[0]
        existing_usage_type = UsageType.for_endpoint(existing_endpoint)
        byok_config = (
            _get_byok_provider(workspace.id, existing_endpoint.provider, byok_configs)
            if existing_usage_type.is_byok()
            else None
        )
        return _gateway_authorize_response(
            authorization=existing_authorization,
            workspace_id=workspace.id,
            **_openai_response_fields(request, api_key, workspace, existing_candidates),
            key_hash=api_key.hash,
            model=existing_model,
            endpoint=existing_endpoint,
            requested_model_id=requested_model_id,
            model_usage_type=existing_usage_type,
            limit_usage_type=UsageType.coerce(existing_authorization.usage_type),
            estimate=existing_authorization.estimated_microdollars,
            credit_reservation_id=existing_authorization.credit_reservation_id,
            byok_config=byok_config,
            byok_configs=byok_configs,
            region=existing_authorization.region or region,
            settings=settings,
            broadcast_destinations=broadcast_destinations,
            endpoint_candidates=existing_candidates,
            idempotent_replay=True,
            custom_model=None,
            stage_d_reason_override="replayed",
            async_request=request, async_body=body,
            async_federated=bool(workspace.federated_home or api_key.federated_home),
            # Replays never re-freeze prices; pricing_effective_at is assigned later.
            async_effective_at=None,
        )

    _typed_store = typed_billing_store(STORE)

    def _lookup_replay(
        fallback: list[tuple[Model, ModelEndpoint]] | None = None,
    ) -> dict[str, Any] | None:
        from trusted_router.storage_legacy_trust import BillingPausedError
        try:
            existing_authorization = (
                _typed_store.get_typed_authorization_by_idempotency(
                    workspace.id, api_key.hash, request_idempotency_key,
                )
                if _typed_store is not None
                else STORE.get_gateway_authorization_by_idempotency_key(
                    workspace.id, api_key.hash, request_idempotency_key,
                )
            )
        except BillingPausedError as exc:
            if settings.speculative_provider_shadow_enabled:
                with speculation_shadow.isolate("reason"):
                    speculation_shadow.reason("billing_paused")
            raise api_error(403, "billing_paused", ErrorType.FORBIDDEN) from exc
        except LeasedOutcomeUnknown as exc:
            raise api_error(
                503, "Authorization unavailable; retry", ErrorType.SERVICE_UNAVAILABLE, headers={"Retry-After": "1"},
            ) from exc

        if existing_authorization is not None:
            if (
                existing_authorization.idempotency_fingerprint != request_fingerprint
                and not _video_cross_region_replay_matches(
                    existing_authorization, workspace.id, api_key.hash,
                    fingerprint_body, request_idempotency_key,
                )
                and not _batch_item_replay_matches(
                    existing_authorization, workspace.id, api_key.hash,
                    fingerprint_body, request_idempotency_key,
                )
            ):
                raise api_error(
                    409,
                    "Idempotency key was already used for a different gateway request",
                    ErrorType.CONFLICT,
                )
            return _replay_response(existing_authorization, fallback)
        return None

    early_video_replay = catalog_video_request and (
        body.video_resolution is not None
        or bool(presented_idempotency_key and body.request_fingerprint)
    )
    if early_video_replay:
        # Recover frozen video terms before live catalog filtering can reject
        # a retry. This indexed read never reserves funds: the transaction below
        # still arbitrates concurrent first requests atomically after a miss.
        replay = _lookup_replay()
        if replay is not None:
            return replay

    video_allowed_providers = _video_allowed_providers_header(request, body.route_type)
    if catalog_video_request:
        prepare_live_routing()

    candidate_request = CandidateRequest(
        route_type=body.route_type,
        route_model_id=route_model_id,
        routing_body=body_dict,
        body_region=body.region,
        video_resolution=body.video_resolution,
        video_allowed_providers=video_allowed_providers,
        custom_model=False,
    )
    route_plan = plan_route(candidate_request, settings, region=region)
    featherless_request = route_model_id.startswith(featherless_on_demand.PREFIX)
    if featherless_request and (body.models or body.service_tier or body.route_type != "chat.completions"):
        raise api_error(400, "Use one Featherless chat model without a service tier", ErrorType.BAD_REQUEST)
    route_preferences = route_plan.preferences
    if key_low_cost_only and str(route_preferences.usage_type or "").lower() == "byok":
        raise low_cost_scope_error(requested_model_id, control_origin=control_origin)
    effective_route_preferences = route_preferences
    if not catalog_video_request:
        # Fingerprint before resolution-triggered replay; video requests can
        # replay earlier using their frozen execution envelope.
        fingerprint_body, request_fingerprint = prepare_fingerprint()
        if body.video_resolution is not None or (featherless_request and presented_idempotency_key):
            replay = _lookup_replay()
            if replay is not None:
                return replay

    # The authorization's one clock reading. The estimate, the pricing
    # snapshot and the stored created_at all use it, and settlement prices a
    # request without a snapshot at created_at. Two readings would hold a
    # request at one tariff and bill it at another whenever a scheduled price
    # change fell between them.
    pricing_effective_at = dt.datetime.now(dt.UTC)
    # The prompt estimate the hold is reserved on; chat routing also sends a
    # request only to models whose window holds it.
    input_tokens = body.estimated_input_tokens
    # Only after authentication and replay checks. No catalog scan, network
    # access in a transaction, or second quote during endpoint filtering.
    if featherless_request:
        host = ModelEndpoint(
            id=route_model_id + featherless_on_demand.SUFFIX, model_id=route_model_id,
            provider="featherless", usage_type="Credits",
            upstream_id=route_model_id.removeprefix(featherless_on_demand.PREFIX),
        )
        if not _routing.endpoint_matches_provider(
            host, route_preferences, _routing._required_privacy_postures(route_preferences),
        ):
            raise api_error(400, "No route candidates match the requested provider filters", ErrorType.MODEL_NOT_SUPPORTED)
    with featherless_on_demand.quoted(route_model_id, at=pricing_effective_at) as quote:
        resolved_candidates = resolve_candidates(
            route_plan, candidate_request, region=region, at=pricing_effective_at,
            prompt_tokens=input_tokens,
            completion_tokens=body.max_tokens or body.max_completion_tokens or 0,
            output_tokens=body.output_estimate,
        )
    effective_route_preferences = resolved_candidates.effective_preferences
    endpoint_candidates = _workspace_origin_candidates(
        workspace, api_key, settings, resolved_candidates.candidates,
    )
    if key_low_cost_only and endpoint_candidates:
        endpoint_candidates = filter_low_cost_candidates(
            endpoint_candidates,
            at=pricing_effective_at,
            service_tier=body.service_tier,
        )
        if not endpoint_candidates:
            raise low_cost_scope_error(requested_model_id, control_origin=control_origin)
    byok_configs = _byok_configs_for_candidates(
        endpoint_candidates, workspace.id,
        folded_rows=folded_byok,
    )
    # Routing ranks the origin-filtered candidates, never the unfiltered set.
    resolved_candidates = replace(resolved_candidates, candidates=endpoint_candidates)
    byok_providers = _byok_present_providers(endpoint_candidates, workspace.id, byok_configs)
    additional_cost_reservation = speech_quote if is_speech_request else body.additional_cost_reservation_microdollars
    if is_transcription_request:
        additional_cost_reservation = transcription_quote
    if is_design:
        additional_cost_reservation = design_billing.JUICE_V1.hold

    affinity: Affinity = "none"

    def rerank(
        candidates: list[tuple[Model, ModelEndpoint]], preferences: RoutePreferences,
    ) -> list[tuple[Model, ModelEndpoint]]:
        nonlocal affinity
        # Process-local health and session affinity: outside the pure pipeline.
        ranked, affinity = ROUTING_STATE.rank_with_affinity(
            candidates, preferences, region=region,
            session=(api_key.hash, requested_model_id, region, body.cache_affinity_key)
            if body.cache_affinity_key else None,
        )
        # A provider whose TrustedRouter account just ran out of funds keeps
        # its prepaid routes behind every other eligible candidate.
        return ROUTING_STATE.demote_funding_held(ranked)

    rampart_bps = RAMPART_FEE_BASIS_POINTS if body.rampart_applied else 0
    receipt_fee_basis_points = SIGNED_RECEIPT_TOTAL_FEE_BASIS_POINTS if body.inference_receipt else 0
    try:
        candidate_outcome = finish_candidates(
            route_plan,
            resolved_candidates,
            route_type=body.route_type,
            byok_providers=byok_providers,
            estimated_input_tokens=input_tokens,
            output_tokens=body.output_estimate,
            service_tier=body.service_tier,
            additional_cost_reservation=additional_cost_reservation,
            video_resolution=body.video_resolution,
            at=pricing_effective_at,
            user_model_prices=None,
            partner_mode=partner_mode,
            rerank=rerank,
            rampart_bps=rampart_bps,
            receipt_total_bps=receipt_fee_basis_points,
            include_byok_in_limit=api_key.include_byok_in_limit,
        )
    except NamedChainRefusal as refusal:
        if refusal.event == "filtered":
            logger.info(
                "billing.authorize_named_chain_filtered_by_request workspace_id=%s "
                "request_id=%s model=%s region=%s",
                workspace.id,
                getattr(request.state, "request_id", None),
                _log_value(route_model_id),
                _log_value(region),
            )
        else:
            logger.warning(
                "billing.authorize_named_chain_unavailable workspace_id=%s request_id=%s "
                "model=%s region=%s",
                workspace.id,
                getattr(request.state, "request_id", None),
                _log_value(route_model_id),
                _log_value(region),
            )
        raise refusal.error from None
    endpoint_candidates = candidate_outcome.candidates
    service_tier = candidate_outcome.service_tier
    model, endpoint = candidate_outcome.model, candidate_outcome.endpoint
    output_tokens = body.output_estimate
    # These exact routes produce one 1K square, never an ordinary chat hold.
    # Check the resolved endpoints as well as the public ID to cover aliases.
    if (
        body.model in _provider_contracts.GEMINI_1K_IMAGES
        or endpoint.model_id in _provider_contracts.GEMINI_1K_IMAGES
        or (is_image_request and any(
            ep.model_id in _provider_contracts.GEMINI_1K_IMAGES for _, ep in endpoint_candidates
        ))
    ):
        if not is_image_request or output_tokens != 1120:
            raise api_error(400, "Single 1K image requires exactly 1120 output tokens", ErrorType.BAD_REQUEST)
    # Two figures (authorize_candidates.hold_output_tokens): the estimate is
    # the spend ceiling, the reservation is the credit hold. Every adjustment
    # below applies to both; they part only in the output tokens priced.
    model_estimate = candidate_outcome.model_estimate
    model_reservation = candidate_outcome.model_reservation
    model_usage_type = UsageType.for_endpoint(endpoint)
    if is_design:
        if endpoint.id != design_billing.ENDPOINT or model_usage_type != UsageType.CREDITS:
            raise api_error(400, "Design purchases require the fixed prepaid tariff", ErrorType.BAD_REQUEST)
        model_estimate = model_reservation = 0
    if (is_transcription_request and not transcription_spec.token_billed) or (is_speech_request and not speech_spec.token_billed):
        # Duration/characters are not tokens. The complete frozen quote is held below.
        model_estimate = model_reservation = 0
    has_credit_candidate = bool(rampart_bps) or any(
        UsageType.for_endpoint(candidate_endpoint) == UsageType.CREDITS
        for _candidate_model, candidate_endpoint in endpoint_candidates
    )
    reservation_usage_type = UsageType.CREDITS if has_credit_candidate else UsageType.BYOK
    starter_gate = starter_session_gate.EXEMPT
    if (
        has_credit_candidate
        and not is_monitor_request
        and settings.starter_session_gate_enabled
        and not workspace.federated_home
        and not api_key.federated_home
    ):
        # Only a request that can spend credits can spend starter credit; a
        # BYOK-only request is the customer's own provider account. A
        # federated shadow's funding lives on its home plane, not this ledger.

        def _has_existing_authorization() -> bool:
            if not request_idempotency_key:
                return False
            existing = (
                _typed_store.get_typed_authorization_by_idempotency(
                    workspace.id, api_key.hash, request_idempotency_key,
                )
                if _typed_store is not None
                else STORE.get_gateway_authorization_by_idempotency_key(
                    workspace.id, api_key.hash, request_idempotency_key,
                )
            )
            return existing is not None

        starter_gate = _starter_session_gate(
            request, workspace, body.session_id, settings,
            has_existing_authorization=_has_existing_authorization,
        )
    if receipt_fee_basis_points and not rampart_bps and partner_mode is None:
        model_estimate = signed_receipt_price_microdollars(model_estimate, receipt_fee_basis_points)
        model_reservation = signed_receipt_price_microdollars(model_reservation, receipt_fee_basis_points)
    # Video candidates are either fixed-quote or output-token billed. Reserve
    # the largest possible route charge, not the sum of mutually exclusive routes.
    estimate = max(model_estimate, additional_cost_reservation) if is_video_request else model_estimate + additional_cost_reservation
    reservation = (
        max(model_reservation, additional_cost_reservation) if is_video_request
        else model_reservation + additional_cost_reservation
    )
    broadcast_destinations = [
        payload
        for destination in _broadcast_destinations_for_authorize(workspace.id)
        if (payload := gateway_destination_payload(destination)) is not None
    ]
    native_batch_eligible = _native_batch_eligibility(
        route_type=body.route_type,
        retention_allowed=native_retention_allowed,
        model_usage_type=model_usage_type,
        custom_model=None,
        broadcast_destinations=broadcast_destinations,
        requested_model_id=requested_model_id,
        endpoint=endpoint,
    )
    if _typed_store is None and (catalog_video_request or body.video_resolution is None):
        replay = _lookup_replay(endpoint_candidates)
        if replay is not None:
            return replay
    # Suspension stops NEW authorizations. Resolve replay first so a lost
    # response can be recovered and in-flight work can settle under frozen terms.
    app_markup_basis_points, app_owner_user_id = _oauth_app_terms_for_key(api_key)
    if is_design and app_markup_basis_points:
        raise api_error(400, "Design purchases do not support app markups", ErrorType.BAD_REQUEST)
    if app_markup_basis_points > 0:
        # Settle-side caps compare against this frozen hold. If authorize held
        # only the base, those caps would claw the app markup back at settle.
        estimate += app_markup_microdollars(estimate, app_markup_basis_points)
        reservation += app_markup_microdollars(reservation, app_markup_basis_points)
    # Use a fresh uuid, never derived from
    # the caller's Idempotency-Key: a deterministic id would outlive its
    # 30-day authorization row inside the 400-day tr_credit_movement PK
    # (silently dropping a later payout).
    authorization_id = _new_gateway_authorization_id()
    standard_endpoint_pricing = (
        partner_mode is None
        and not rampart_bps
        and additional_cost_reservation == 0
        and not native_batch_eligible
    )
    stage_d_reason = _stage_d_eligibility_reason(
        eligibility_enabled=settings.stage_d_eligibility_enabled and not api_key.budget_strict,
        workspace_id=workspace.id,
        pilot_workspace_ids=settings.stage_d_pilot_workspaces,
        heartbeat_enabled=settings.stage_d_heartbeat_enabled,
        boot_accepted=bool(boot_context["boot_verified"]),
        heartbeat_declared=bool(boot_context.get("heartbeat_declared", False)),
        require_heartbeat_declaration=settings.stage_d_require_heartbeat_declaration,
        stream=body.stream,
        route_type=body.route_type,
        endpoint_candidates=endpoint_candidates,
        pricing_effective_at=pricing_effective_at,
        standard_endpoint_pricing=standard_endpoint_pricing,
        service_tier=service_tier,
        settlement_backend=(
            _typed_store is not None
            and getattr(_typed_store, "request_record_write_mode", "legacy") == "typed"
        ),
    )
    pricing_snapshot = None
    video_snapshot = (
        video_pricing_snapshot(
            (e if body.video_resolution is not None else effective_endpoint(e, at=pricing_effective_at)
             for _m, e in endpoint_candidates),
            output_tokens,
            resolution=body.video_resolution,
        )
        if body.route_type == "videos" else None
    )
    # Frozen prices also bound estimated usage on reviewed Abliterate routes.
    # This is a billing contract, not admission to streaming heartbeats.
    if (
        stage_d_reason != "ok"
        and body.route_type in {"chat.completions", "responses", "messages"}
        and standard_endpoint_pricing
        and service_tier not in {"priority", "auto"}
        and receipt_fee_basis_points == 0
        and app_markup_basis_points == 0
        and _typed_store is not None
        and getattr(_typed_store, "request_record_write_mode", "legacy") == "typed"
        and endpoint_candidates
        and all(
            candidate_model.id in ESTIMATED_USAGE_SNAPSHOT_MODELS
            and candidate_endpoint.provider == "abliterate"
            and UsageType.for_endpoint(candidate_endpoint) == UsageType.CREDITS
            for candidate_model, candidate_endpoint in endpoint_candidates
        )
    ):
        stage_d_reason = ESTIMATED_USAGE_SNAPSHOT_REASON
    if is_speech_request and speech_spec.token_billed:
        if app_markup_basis_points:
            raise api_error(400, "Speech does not support app markups", ErrorType.BAD_REQUEST)
        stage_d_reason = SPEECH_SNAPSHOT_REASON
    if is_transcription_request and transcription_spec.token_billed:
        if app_markup_basis_points:
            raise api_error(400, "Transcription does not support app markups", ErrorType.BAD_REQUEST)
        stage_d_reason = TRANSCRIPTION_SNAPSHOT_REASON
    if is_fetch_request:
        stage_d_reason = FETCH_SNAPSHOT_REASON
    if featherless_request:
        if quote is None or endpoint_candidates != [(model, quote)] or len(quote.price_tiers) != 1:
            raise api_error(400, "No exact Featherless quote", ErrorType.MODEL_NOT_SUPPORTED)
        stage_d_reason = featherless_on_demand.SNAPSHOT_REASON
        pricing_document = endpoint_pricing_document([quote])
        pricing_document["featherless"] = {
            "context": quote.context_length, "limit": quote.max_completion_tokens,
            "tools": "tools" in quote.supported_parameters,
        }
        pricing_snapshot = canonical_pricing_snapshot(pricing_document)
    elif stage_d_reason in {"ok", ESTIMATED_USAGE_SNAPSHOT_REASON, SPEECH_SNAPSHOT_REASON, TRANSCRIPTION_SNAPSHOT_REASON, FETCH_SNAPSHOT_REASON}:
        pricing_document = endpoint_pricing_document(
            effective_endpoint(candidate_endpoint, at=pricing_effective_at)
            for _candidate_model, candidate_endpoint in endpoint_candidates
        )
        if is_fetch_request:
            pricing_document["fetch_upstream_cost_microdollars"] = FETCH_UPSTREAM_COST_MICRODOLLARS
        pricing_snapshot = canonical_pricing_snapshot(pricing_document)


    credit_reservation_id: str | None = None
    idempotent_replay = False
    peanut_ack = None
    # C1 removed the workspace cohort/denylist brake: GCP now always uses typed
    # billing when the store exposes that capability. Emergency rollback is the
    # previous deploy revision; the memory store below remains the test twin.
    if _typed_store is not None:
        import datetime as _dt

        from trusted_router.spend_windows import (
            enforced_window_limits,
            key_window_read_timestamp_headers,
            remember_spend_window_decision,
            spend_window_headers,
            spend_window_limit_error_message,
        )
        from trusted_router.storage_gcp_authorize import AuthorizeOutcome
        from trusted_router.storage_gcp_counters import key_usage_shard_count

        # Provider-native batches have a 24-hour completion window. Keep their
        # holds alive for two extra hours so a completion at the deadline can
        # still settle idempotently; ordinary request reservations remain 2h.
        reservation_ttl_seconds = _authorization_ttl_seconds(body.route_type)
        expires_at = _dt.datetime.now(_dt.UTC) + _dt.timedelta(seconds=reservation_ttl_seconds)
        # Per-window key caps (approximate). Omitted entirely for a BYOK
        # request on a key that excludes BYOK from its caps — same rule the
        # lifetime cap applies (authorize_atomic's window_limits contract).
        is_byok_request = not has_credit_candidate
        window_limits = (
            {}
            if is_byok_request and not api_key.include_byok_in_limit
            else enforced_window_limits(api_key)  # {} in alert mode → never blocks
        )
        key_usage_shards = key_usage_shard_count(api_key)
        # A stream's ceiling beside its hold (docs/design/fast-admission-streams.md
        # section 12.4, PR 4): with fastpath_stream_ceiling, a stream whose
        # reservation is below its estimate is admitted with the estimate as
        # its ceiling, and its owner cuts it there; 0 sends none.
        stream_ceiling = _fastpath.stream_ceiling(
            enabled=settings.fastpath_stream_ceiling, stream=bool(body.stream),
            reservation=reservation, estimate=estimate,
        )
        # The fast path's pilot (docs/design/fast-admission-pilot.md): a
        # request in the cohort is admitted by the front door under a lease,
        # and the typed store then reserves nothing for it; any other answer,
        # or no front door, is today's path. Decided here, with the estimate,
        # the key's caps and the boot in hand, before any hold is taken.
        # Made here only where the lease is to be told of it.
        fastpath_reservation_id = (
            fastpath_marks.new_reservation_id() if settings.fastpath_marks_settles_of(workspace.id) else None)
        try:
            admitted = _fastpath_admission(
                settings,
                workspace_id=workspace.id,
                authorization_id=authorization_id,
                # The lease holds the reservation; the row keeps the estimate.
                estimate=reservation,
                stream=bool(body.stream),
                standard_endpoint_pricing=standard_endpoint_pricing,
                # Every candidate priced in credits: a BYOK fallback books no
                # credit usage today, and a lease would charge it.
                credit_funded=has_credit_candidate
                and all(UsageType.for_endpoint(e) == UsageType.CREDITS for _m, e in endpoint_candidates),
                boot_verified=bool(boot_context["boot_verified"]),
                boot_kid=boot_auth.kid if boot_auth is not None else None,
                service_tier=body.service_tier,
                # The edge's key.federated and workspace.federated, and its
                # policy.monitor_key (fast-admission-widening.md section 4(c)).
                federated=bool(workspace.federated_home or api_key.federated_home),
                monitor_key=is_monitor_request,
                # A lifetime cap, or spend windows fastpath_pilot_key_windows does
                # not cover (e2-key-windows section 5; the edge policy carries it).
                key_capped=_fastpath.pilot_key_capped(settings.fastpath_pilot_key_windows, api_key),
                budget_strict=bool(api_key.budget_strict),
                app_markup=app_markup_basis_points > 0,
                # The leased settle writes its records, its resolved intent and
                # its activity row in one commit: it needs the durable outboxes.
                records_durable=_fastpath.records_durable(settings.settle_outbox_enabled, _typed_store),
                # A stream joins only as docs/design/fast-admission-streams.md
                # section 5.1 says: the enclave heartbeats it (Stage D ok, the
                # boot declared it), the lease's snapshot reap matches Python's,
                # and its hold is its ceiling, or its admission carries its
                # estimate as its ceiling.
                stage_d_reason=stage_d_reason,
                heartbeat_declared=bool(boot_context.get("heartbeat_declared", False)),
                hold_is_ceiling=reservation == estimate or stream_ceiling > 0,
                ceiling=stream_ceiling,
                admission=fastpath_marks.admission(
                    authorization_id=authorization_id, reservation_id=fastpath_reservation_id,
                    workspace_id=workspace.id, key_hash=api_key.hash, idempotency_key=request_idempotency_key,
                    fingerprint=request_fingerprint, estimate=estimate,
                ) if fastpath_reservation_id is not None else "",
            )
        except _fastpath.MalformedLeaseId as exc:
            # A Lease field that is present but malformed is never treated as
            # absent: release the hold and answer 503 with Retry-After 1, as
            # for a lease refusal, instead of writing an unguarded row.
            _fastpath_release_after_failure(
                settings, exc.admitted, authorization_id=authorization_id,
                boot_kid=boot_auth.kid if boot_auth is not None else None,
            )
            raise api_error(
                503,
                "Authorization unavailable; retry",
                ErrorType.SERVICE_UNAVAILABLE,
                headers={"Retry-After": "1"},
            ) from exc

        def release_after_error() -> None:
            if admitted is not None:
                # Admitted under a lease, but no authorization row: give the
                # hold back now, so it is not held until the lease drains.
                _fastpath_release_after_failure(
                    settings, admitted, authorization_id=authorization_id,
                    boot_kid=boot_auth.kid if boot_auth is not None else None,
                )

        try:
            opening_ms = None
            if (body.peanut_open_ms is not None and admitted is None and stage_d_reason == "ok"
                    and boot_context["boot_verified"] and boot_context["heartbeat_declared"]
                    and boot_auth is not None and boot_context["raw_body"]
                    and body.model == _provider_contracts.PEANUT_ID and not body.models
                    and body.route_type == "chat.completions" and body.stream is True
                    and body.region in _provider_contracts.EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL[
                        "trustedrouter", _provider_contracts.PEANUT_ID]
                    and len(endpoint_candidates) == 1 and endpoint.id == _provider_contracts.PEANUT_ENDPOINT
                    and settings.heartbeat_grace_seconds + 60 < reservation_ttl_seconds):
                opening_ms = body.peanut_open_ms
            with gateway_phase("store_ms", after="post_commit_ms"):
                outcome, authorization = _typed_store.authorize_gateway_typed(
                    workspace_id=workspace.id,
                    key_hash=api_key.hash,
                    authorization_id=authorization_id,
                    estimate=estimate,
                    reservation=reservation,
                    has_credit_candidate=has_credit_candidate,
                    reservation_usage_type=reservation_usage_type,
                    model_id=model.id,
                    provider=endpoint.provider,
                    requested_model_id=requested_model_id,
                    candidate_model_ids=[m.id for m, _e in endpoint_candidates],
                    region=region,
                    endpoint_id=endpoint.id,
                    candidate_endpoint_ids=[e.id for _m, e in endpoint_candidates],
                    idempotency_key=request_idempotency_key,
                    tags=effective_tags,
                    idempotency_fingerprint=request_fingerprint,
                    app_id=api_key.app_id,
                    app_markup_basis_points=app_markup_basis_points,
                    receipt_fee_basis_points=receipt_fee_basis_points,
                    rampart_fee_basis_points=rampart_bps,
                    app_owner_user_id=app_owner_user_id,
                    key_usage_shards=key_usage_shards,
                    # The entity is already authenticated; a no-op reserve
                    # UPDATE would still lock uncapped usage counter rows.
                    # Window caps are enforced separately on a snapshot.
                    skip_key_limit=api_key.limit_microdollars is None and not api_key.budget_strict,
                    strict_budget=api_key.budget_strict,
                    strict_budget_alert_only=api_key.budget_alert_only,
                    # Metadata only selects the path; sequential reserve still
                    # checks the authoritative row for BYOK exclusions.
                    speculate_key_limit=(
                        api_key.limit_microdollars is not None
                        and (has_credit_candidate or api_key.include_byok_in_limit)
                    ),
                    custom_model_id=None,
                    custom_model_revision=None,
                    custom_model_markup_basis_points=0,
                    custom_model_owner_user_id="",
                    user_provided_model_id=None,
                    user_provided_model_revision=None,
                    user_model_prompt_price_microdollars_per_m=None,
                    user_model_completion_price_microdollars_per_m=None,
                    user_model_owner_user_id=None,
                    additional_cost_reservation_microdollars=additional_cost_reservation,
                    native_batch_eligible=native_batch_eligible,
                    expires_at=expires_at,
                    window_limits=window_limits or None,
                    pricing_snapshot=pricing_snapshot,
                    video_pricing_snapshot=video_snapshot,
                    stage_d_reason=stage_d_reason,
                    stage_d_prompt_tokens=input_tokens,
                    **({"peanut_open_ms": opening_ms} if opening_ms is not None else {}),
                    stage_d_max_output_tokens=output_tokens,
                    stage_d_boot_kid=(
                        boot_auth.kid
                        if boot_context["boot_verified"] and boot_auth is not None
                        else None
                    ),
                    invocation_nonce=body.invocation_nonce,
                    gateway_request_id=body.gateway_request_id,
                    created_at=pricing_effective_at,
                    fastpath_envelope=admitted.envelope if admitted is not None else None,
                    fastpath_end_of_life=(
                        admitted.end_of_life.isoformat().replace("+00:00", "Z")
                        if admitted is not None
                        else None
                    ),
                    fastpath_lease_id=admitted.lease_id if admitted is not None else None,
                    fastpath_mark=functools.partial(fastpath_marks.lease_mark, settings),
                    fastpath_reservation_id=fastpath_reservation_id,
                    lease_headroom_503=settings.fastpath_lease_headroom_503,
                    lease_headroom_floor=settings.fastpath_lease_headroom_503_floor_micro,
                )
        except LeasedOutcomeUnknown as exc:
            if not exc.commit_could_be_sent:
                # A checked replay failed before any commit of this attempt
                # could have been sent, so release only this attempt's fresh
                # lease hold before asking the caller to retry; any existing
                # authorization's hold stays untouched.
                release_after_error()
            elif admitted is not None:
                # The leased insert's outcome is unknown and could not be read
                # back, or a replay's reservation binding disagreed with its
                # scope after a commit could have been sent: any lease hold
                # stays, so a row that landed keeps it; a row that did not land
                # leaves the hold to end uncharged at its end of life. Only the
                # slot goes.
                cause = (
                    "replay reservation mismatch"
                    if exc.reason == "replay_reservation_mismatch"
                    else "insert outcome unknown"
                )
                logger.error(
                    "fastpath pilot hold kept, %s authorization_id=%s workspace_id=%s",
                    cause,
                    authorization_id,
                    workspace.id,
                )
            raise api_error(
                503, "Authorization unavailable; retry", ErrorType.SERVICE_UNAVAILABLE, headers={"Retry-After": "1"},
            ) from exc
        except conflict_store_error_types() as exc:
            release_after_error()
            # The generic 503 request log cannot identify a tenant hot row.
            # Emit only safe billing metadata so an operator can reshard the
            # affected workspace without ever logging a key, prompt, or body.
            # request_id and error_class ride in the message so this line can
            # be joined with the app-level ``storage.transaction_aborted`` line
            # that answers the re-raise (the console formatter drops ``extra``).
            logger.warning(
                "billing.authorize_contention request_id=%s workspace_id=%s error_class=%s",
                getattr(request.state, "request_id", None),
                workspace.id,
                type(exc).__name__,
                extra={
                    "request_id": getattr(request.state, "request_id", None),
                    "workspace_id": workspace.id,
                    "requested_model": requested_model_id,
                    "estimated_microdollars": estimate,
                    "candidate_count": len(endpoint_candidates),
                    "key_usage_shards": key_usage_shards,
                    "error_class": type(exc).__name__,
                },
            )
            raise
        except transient_store_error_types() as exc:
            from trusted_router.strict_budget import StrictBudgetBusy

            release_after_error()
            # Keep enough tenant-safe context to distinguish a Spanner
            # deadline, service outage, session exhaustion, or retry failure.
            # The request body, raw key, prompt, and output stay out of logs.
            logger.warning(
                "%s request_id=%s workspace_id=%s "
                "error_class=%s",
                "billing.authorize_strict_budget_busy"
                if isinstance(exc, StrictBudgetBusy)
                else "billing.authorize_storage_unavailable",
                getattr(request.state, "request_id", None),
                workspace.id,
                type(exc).__name__,
                extra={
                    "request_id": getattr(request.state, "request_id", None),
                    "workspace_id": workspace.id,
                    "requested_model": requested_model_id,
                    "estimated_microdollars": estimate,
                    "candidate_count": len(endpoint_candidates),
                    "key_usage_shards": key_usage_shards,
                    "error_class": type(exc).__name__,
                },
            )
            if isinstance(exc, CreditRebalanceBusy):
                # The designed 503 for credit that is spread across shards
                # while the rebalance cooldown is held. The app's handler
                # answers it as any StoreUnavailable; this line is its mark.
                _log_credit_rebalance_busy(
                    workspace.id,
                    request_id=getattr(request.state, "request_id", None),
                    trace_id=_cloud_trace_id(request),
                )
            elif isinstance(exc, CreditHeadroomRaced):
                # The designed 503 for headroom the workspace's own
                # concurrent requests took on every bounded repair. The
                # app's handler answers it as any StoreUnavailable; this
                # line is its mark.
                _log_credit_headroom_raced(
                    workspace.id,
                    request_id=getattr(request.state, "request_id", None),
                    trace_id=_cloud_trace_id(request),
                )
            elif isinstance(exc, StrictBudgetBusy):
                # The designed 503 for a strict key that could not get its
                # per-process admission slot. The app's handler answers it
                # with the strict-busy 503; this line is its mark.
                _log_strict_budget_busy(
                    workspace.id,
                    request_id=getattr(request.state, "request_id", None),
                    trace_id=_cloud_trace_id(request),
                )
            raise
        except BaseException:
            release_after_error()
            raise
        window_decision = getattr(outcome, "rate_limit", None)
        remember_spend_window_decision(request, window_decision)
        if (
            outcome == AuthorizeOutcome.IDEMPOTENCY_MISMATCH
            or outcome.startswith(AuthorizeOutcome.KEY_WINDOW_LIMIT_EXCEEDED)
        ) and request_idempotency_key and (
            (is_video_request and body.request_fingerprint)
            or _is_batch_item(fingerprint_body, request_idempotency_key)
        ):
            # Only a rejected video or batch item pays this lookup: a read of
            # the reservation by its key, and one of the authorization that it
            # names, or two when the typed table does not hold that one. A
            # window precheck can reject before the atomic idempotency check
            # when the original job consumed its budget. Recover only that
            # exact hold; neither path made a provider call.
            try:
                existing_authorization = _typed_store.get_typed_authorization_by_idempotency(
                    workspace.id, api_key.hash, request_idempotency_key,
                )
            except BaseException as exc:
                # Neither outcome wrote an authorization row, so a hold that a
                # lease granted this attempt has nobody else to release it.
                release_after_error()
                if isinstance(exc, LeasedOutcomeUnknown):
                    raise api_error(
                        503, "Authorization unavailable; retry", ErrorType.SERVICE_UNAVAILABLE, headers={"Retry-After": "1"},
                    ) from exc
                raise
            if _video_cross_region_replay_matches(
                existing_authorization, workspace.id, api_key.hash,
                fingerprint_body, request_idempotency_key,
            ) or _batch_item_replay_matches(
                existing_authorization, workspace.id, api_key.hash,
                fingerprint_body, request_idempotency_key,
            ):
                # The slot, and the hold a lease granted this attempt, which
                # the stored job does not use: given back, as every replay.
                release_after_error()
                return _replay_response(existing_authorization, endpoint_candidates)
        if outcome == "billing_paused":
            if settings.speculative_provider_shadow_enabled:
                with speculation_shadow.isolate("reason"):
                    speculation_shadow.reason("billing_paused")
            raise api_error(403, "billing_paused", ErrorType.FORBIDDEN)
        if outcome == AuthorizeOutcome.LEASE_HEADROOM:
            # The balance covers the hold; the fast path's leases hold the
            # headroom it needs (fastpath_lease_headroom_503, design section
            # 4.4). Retryable, so a 503 with Retry-After: not the
            # insufficient_credits 402 the enclave remembers for the
            # credential, and no free-credit exhaustion is recorded. Only
            # for a workspace at or above the fast path nodes' floor
            # (fastpath_lease_headroom_503_floor_micro): under it the store
            # answers insufficient_credits below.
            release_after_error()
            raise _lease_headroom_error(
                workspace, reservation=reservation, estimate=estimate, key_id=api_key.hash,
                request_id=getattr(request.state, "request_id", None),
                trace_id=_cloud_trace_id(request),
            )
        if outcome in AuthorizeOutcome.LEASE_REFUSAL_OUTCOMES:
            # The keyed tr_lease check refused before any callback run finished
            # its statements (before the commit mark was set; missing lease,
            # retired lease, or created_at before admit_floor), so nothing was
            # written. Give the hold back and answer 503 with Retry-After, as
            # today's failed leased insert does.
            release_after_error()
            logger.warning(
                "fastpath pilot leased insert refused reason=%s authorization_id=%s workspace_id=%s",
                str(outcome),
                authorization_id,
                workspace.id,
            )
            raise api_error(
                503,
                "Authorization unavailable; retry",
                ErrorType.SERVICE_UNAVAILABLE,
                headers={"Retry-After": "1"},
            )
        if outcome == AuthorizeOutcome.INSUFFICIENT_CREDITS:
            record_free_credit_exhausted_safely(workspace.id)
            lease_under_floor = getattr(outcome, "lease_under_floor", None)
            if lease_under_floor is not None:
                # Live leases hold the shortfall, but the workspace is under
                # the nodes' floor, so this is the 402 and not the
                # lease-headroom 503. The answer below is the 402's own,
                # unchanged; this line is what counts these.
                _log_lease_under_floor(
                    workspace, lease_under_floor, reservation=reservation, estimate=estimate,
                    key_id=api_key.hash, request_id=getattr(request.state, "request_id", None),
                )
            # With the read of the credit rows the refusal stands on, this
            # internal route only: the edge's decide shadow tells a hold
            # released since Python's read from a refusal to investigate
            # (credit_refusal_read.py).
            raise _insufficient_credits_error(
                workspace, reservation=reservation, estimate=estimate, body=body, input_tokens=input_tokens,
                key_id=api_key.hash, request_id=getattr(request.state, "request_id", None),
                credit_read=getattr(outcome, "credit_read", None),
            )
        if outcome.startswith(AuthorizeOutcome.KEY_WINDOW_LIMIT_EXCEEDED):
            # The window check runs after a lease admission and writes no
            # row: the slot, and the hold a lease granted, are given back.
            release_after_error()
            if window_decision is None:
                raise RuntimeError("typed window rejection omitted its rate-limit verdict")
            # With the read timestamp of the snapshot the refusal evaluated,
            # this internal route only: the edge's decide shadow re-reads the
            # key's rows at that instant (key windows section 8.2 item 3).
            raise api_error(
                429,
                spend_window_limit_error_message(window_decision),
                ErrorType.KEY_WINDOW_LIMIT_EXCEEDED,
                headers={
                    **spend_window_headers(window_decision, retry_after=True),
                    **key_window_read_timestamp_headers(window_decision),
                },
            )
        if outcome in (AuthorizeOutcome.KEY_LIMIT_EXCEEDED, AuthorizeOutcome.KEY_MISSING):
            # As the window rejection: the lifetime-cap precheck runs after
            # a lease admission too.
            release_after_error()
            raise api_error(402, "API key spend limit exceeded", ErrorType.KEY_LIMIT_EXCEEDED)
        if outcome == AuthorizeOutcome.IDEMPOTENCY_MISMATCH:
            # The slot, and the hold a lease granted this attempt: given back.
            release_after_error()
            raise api_error(
                409,
                "Idempotency key was already used for a different gateway request",
                ErrorType.CONFLICT,
            )
        if authorization is None:
            raise api_error(500, "gateway authorize failed", ErrorType.INTERNAL_ERROR)
        if outcome == AuthorizeOutcome.REPLAY:
            # concurrent-race replay: respond from the STORED authorization.
            # Our provisional slot belongs to the id that lost the race, not
            # to the stored authorization — give it back; and the hold a
            # lease granted this attempt, which the stored one does not use.
            release_after_error()
            return _replay_response(authorization, endpoint_candidates)
        credit_reservation_id = authorization.credit_reservation_id
        if opening_ms is not None and outcome == AuthorizeOutcome.ACCEPTED and authorization.heartbeat_seq == 1:
            from trusted_router.peanut_open import acknowledge_opening

            peanut_ack = acknowledge_opening(authorization, opening_ms, expires_at, boot_context["raw_body"])
    else:
        from trusted_router.spend_windows import (
            KeyLimitExceeded,
            KeyWindowLimitExceeded,
            remember_spend_window_decision,
            spend_window_headers,
            spend_window_limit_error_message,
        )
        from trusted_router.storage_legacy_trust import BillingPausedError, legacy_pause_epoch
        from trusted_router.strict_budget import StrictBudgetBusy

        expected_pause_epoch = (
            legacy_pause_epoch(STORE, workspace.id)
            if settings.spend_lease_trust_eligibility_enabled else None
        )
        try:
            with gateway_phase("store_ms", after="post_commit_ms"):
                # A key cap counts outstanding spend ceilings: the key takes
                # the estimate, the workspace's credits the reservation.
                key_limit_reservation = STORE.reserve_key_limit(
                    api_key.hash,
                    estimate,
                    usage_type=reservation_usage_type,
                )
            window_decision = key_limit_reservation.window_decision
            remember_spend_window_decision(request, window_decision)
        except StrictBudgetBusy:
            # The Postgres store's strict key reserve (storage_postgres.py,
            # reserve_key_limit) takes the same per-process admission slot
            # as the typed authorize: the same designed 503, the same mark.
            # Nothing is held yet, so there is nothing to give back.
            _log_strict_budget_busy(
                workspace.id,
                request_id=getattr(request.state, "request_id", None),
                trace_id=_cloud_trace_id(request),
            )
            raise
        except KeyWindowLimitExceeded as exc:
            remember_spend_window_decision(request, exc.decision)
            # InMemory twin of the typed window rejection (same 429 shape).
            raise api_error(
                429,
                spend_window_limit_error_message(exc.decision),
                ErrorType.KEY_WINDOW_LIMIT_EXCEEDED,
                headers=spend_window_headers(exc.decision, retry_after=True),
            ) from exc
        except KeyLimitExceeded as exc:
            remember_spend_window_decision(request, exc.decision)
            raise api_error(
                402, "API key spend limit exceeded", ErrorType.KEY_LIMIT_EXCEEDED
            ) from exc
        except ValueError as exc:
            raise api_error(
                402, "API key spend limit exceeded", ErrorType.KEY_LIMIT_EXCEEDED
            ) from exc

        settlement = "local"
        authorization_expires_at = (
            (
                dt.datetime.now(dt.UTC)
                + dt.timedelta(seconds=_authorization_ttl_seconds(body.route_type))
            )
            .isoformat()
            .replace("+00:00", "Z")
            if _is_native_batch_route(body.route_type)
            else None
        )
        credit_reservation: Reservation | None = None
        if has_credit_candidate:
            try:
                with gateway_phase("store_ms", after="post_commit_ms"):
                    credit_reservation = STORE.reserve(
                        workspace.id,
                        api_key.hash,
                        reservation,
                        idempotency_key=request_idempotency_key,
                        key_reserved_microdollars=key_limit_reservation.reserved_microdollars,
                    )
                credit_reservation_id = credit_reservation.id
            except BillingPausedError as exc:
                if settings.speculative_provider_shadow_enabled:
                    with speculation_shadow.isolate("reason"):
                        speculation_shadow.reason("billing_paused")
                raise api_error(403, "billing_paused", ErrorType.FORBIDDEN) from exc
            except ValueError as exc:
                # The local balance refused. On a peer plane with deferred
                # settlement on, a FEDERATED key falls back to spending on
                # credit at the home plane's ledger rather than 402ing.
                #
                # Local reserve is tried FIRST and this is only the fallback:
                # a workspace that has been explicitly pre-funded by credit
                # transfer must keep spending those transferred credits with
                # local settlement. Reversing the order would strand real
                # money that was deliberately moved here.
                if not _deferred_settlement_applies(settings, api_key):
                    STORE.refund_key_limit(
                        api_key.hash,
                        key_limit_reservation.reserved_microdollars,
                        usage_type=reservation_usage_type,
                    )
                    raise _insufficient_credits_error(
                        workspace, reservation=reservation, estimate=estimate, body=body,
                        input_tokens=input_tokens, key_id=api_key.hash,
                        request_id=getattr(request.state, "request_id", None),
                    ) from exc
                settlement = _DEFERRED_HOME_SETTLEMENT
                authorization_expires_at = _deferred_expires_at(settings)

        create_authorization = functools.partial(
            STORE.create_gateway_authorization,
            workspace_id=workspace.id,
            key_hash=api_key.hash,
            model_id=model.id,
            provider=endpoint.provider,
            usage_type=reservation_usage_type,
            estimated_microdollars=estimate,
            credit_reservation_id=credit_reservation_id,
            key_reserved_microdollars=key_limit_reservation.reserved_microdollars,
            authorization_id=authorization_id,
            requested_model_id=requested_model_id,
            candidate_model_ids=[
                candidate_model.id for candidate_model, _endpoint in endpoint_candidates
            ],
            region=region,
            endpoint_id=endpoint.id,
            candidate_endpoint_ids=[
                candidate_endpoint.id
                for _candidate_model, candidate_endpoint in endpoint_candidates
            ],
            idempotency_key=request_idempotency_key,
            tags=effective_tags,
            idempotency_fingerprint=request_fingerprint,
            app_id=api_key.app_id,
            app_markup_basis_points=app_markup_basis_points,
            receipt_fee_basis_points=receipt_fee_basis_points,
            rampart_fee_basis_points=rampart_bps,
            app_owner_user_id=app_owner_user_id,
            custom_model_id=None,
            custom_model_revision=None,
            custom_model_markup_basis_points=0,
            custom_model_owner_user_id="",
            user_provided_model_id=None,
            user_provided_model_revision=None,
            user_model_prompt_price_microdollars_per_m=None,
            user_model_completion_price_microdollars_per_m=None,
            user_model_owner_user_id=None,
            additional_cost_reservation_microdollars=additional_cost_reservation,
            native_batch_eligible=native_batch_eligible,
            video_pricing_snapshot=video_snapshot,
            settlement=settlement,
            **({"pricing_snapshot": pricing_snapshot, "stage_d_reason": stage_d_reason}
               if stage_d_reason in {SPEECH_SNAPSHOT_REASON, TRANSCRIPTION_SNAPSHOT_REASON, FETCH_SNAPSHOT_REASON, featherless_on_demand.SNAPSHOT_REASON} else {}),
            expires_at=authorization_expires_at,
            # The outstanding increment rides the SAME transaction that
            # inserts the authorization, so an idempotent replay (which
            # returns the pre-existing row and writes nothing) cannot
            # double-count, and a cap refusal cannot leave an authorization
            # behind. Doing it as a separate call could do both.
            deferred_cap_microdollars=(
                settings.federation_deferred_max_outstanding_microdollars
                if settlement == _DEFERRED_HOME_SETTLEMENT
                else None
            ),
            invocation_nonce=body.invocation_nonce,
            gateway_request_id=body.gateway_request_id,
            expected_pause_epoch=expected_pause_epoch,
            created_at=pricing_effective_at.isoformat().replace("+00:00", "Z"),
        )
        try:
            with gateway_phase("store_ms", after="post_commit_ms"):
                authorization = create_authorization()
        except BillingPausedError as exc:
            if settings.speculative_provider_shadow_enabled:
                with speculation_shadow.isolate("reason"):
                    speculation_shadow.reason("billing_paused")
            raise api_error(403, "billing_paused", ErrorType.FORBIDDEN) from exc
        except DeferredSettlementCapReached as cap_exc:
            # The key-limit escrow taken above must come back: nothing on this
            # plane would ever release it for a request that never became an
            # authorization (the reaper only sees authorizations).
            STORE.refund_key_limit(
                api_key.hash,
                key_limit_reservation.reserved_microdollars,
                usage_type=reservation_usage_type,
            )
            raise api_error(
                402,
                "This plane is holding the maximum unsettled spend for this workspace "
                "while the home plane is unreachable; it will clear as settlements are "
                "delivered.",
                ErrorType.DEFERRED_SETTLEMENT_CAP,
                headers={"Retry-After": "30"},
            ) from cap_exc
        except StoreConflict as conflict_exc:
            # DSQL OCC exhausted its retries (a hot outstanding row under
            # burst load will do this). Same rule as the cap arm: the escrow
            # committed OUTSIDE this transaction, so nothing downstream will
            # ever release it for a request that produced no authorization —
            # swallowing this into a bare 503 leaks it silently, forever.
            STORE.refund_key_limit(
                api_key.hash,
                key_limit_reservation.reserved_microdollars,
                usage_type=reservation_usage_type,
            )
            logger.warning(
                "billing.authorize_conflict_after_escrow workspace_id=%s request_id=%s "
                "requested_model=%s estimated_microdollars=%s error_class=%s",
                workspace.id,
                getattr(request.state, "request_id", None),
                _log_value(requested_model_id),
                estimate,
                type(conflict_exc).__name__,
            )
            raise _authorize_contention_error() from conflict_exc
        except BaseException:
            raise
        if authorization.id != authorization_id:

            def refund_replay_hold(
                refund: Callable[[], Any], event_name: str, reserved_microdollars: int
            ) -> None:
                try:
                    refund()
                except Exception as exc:
                    outcome = "rolled_back" if isinstance(exc, StoreConflict) else "unknown"
                    logger.error(
                        "%s workspace_id=%s request_id=%s "
                        "key_hash=%s reserved_microdollars=%s error_class=%s outcome=%s",
                        event_name,
                        _log_value(workspace.id),
                        _log_value(getattr(request.state, "request_id", None)),
                        _log_value(api_key.hash[:12]),
                        reserved_microdollars,
                        type(exc).__name__,
                        outcome,
                    )

            # Stores own the conflict retry budget; an unknown commit outcome makes
            # a blind retry risk double refunds. Durable recovery needs attempt-scoped
            # key holds in the stores, which this change does not add.
            if key_limit_reservation.reserved_microdollars > 0:
                refund_replay_hold(
                    functools.partial(
                        STORE.refund_key_limit,
                        api_key.hash,
                        key_limit_reservation.reserved_microdollars,
                        usage_type=reservation_usage_type,
                    ),
                    "billing.replay_key_refund_failed",
                    key_limit_reservation.reserved_microdollars,
                )
            # Only this workspace/key/idempotency slot can receive our reservation, and
            # the winner already owns it (a replay writes nothing; pointers are only
            # replaced by an armed pause rejection), so no later attempt can attach an
            # unreferenced hold. Holds ONLY once no worker predating the scoped
            # reservation index is running: such a worker hands reservations out by the
            # bare idempotency key. Do not deploy this before that rollout has drained.
            if (
                credit_reservation_id is not None
                and credit_reservation_id != authorization.credit_reservation_id
                and credit_reservation is not None
                and credit_reservation.workspace_id == workspace.id
                and credit_reservation.key_hash == api_key.hash
            ):
                refund_replay_hold(
                    functools.partial(STORE.refund, credit_reservation_id),
                    "billing.replay_credit_refund_failed",
                    credit_reservation.amount_microdollars,
                )
            if (
                authorization.idempotency_fingerprint != request_fingerprint
                and not _batch_item_replay_matches(
                    authorization, workspace.id, api_key.hash,
                    fingerprint_body, request_idempotency_key,
                )
            ):
                raise api_error(
                    409,
                    "Idempotency key was already used for a different gateway request",
                    ErrorType.CONFLICT,
                )
            return _replay_response(authorization)
    if not idempotent_replay:
        # Admitted: only now does this workspace hold the session, so a request
        # refused for credits or limits never blocks another account.
        starter_session_gate.claim(STORE, starter_gate, workspace.id, now=dt.datetime.now(dt.UTC))
    byok_config = (
        _get_byok_provider(workspace.id, endpoint.provider, byok_configs) if model_usage_type.is_byok() else None
    )
    # Measurement only: how often session affinity changes the routed answer.
    # Fixed categories and the gateway region; never the key or any identifier.
    logger.info("gateway.authorize_affinity affinity=%s region=%s", affinity, region)
    reply = _gateway_authorize_response(
        authorization=authorization,
        workspace_id=workspace.id,
        **_openai_response_fields(request, api_key, workspace, endpoint_candidates),
        key_hash=api_key.hash,
        model=model,
        endpoint=endpoint,
        requested_model_id=requested_model_id,
        model_usage_type=model_usage_type,
        limit_usage_type=reservation_usage_type,
        estimate=estimate,
        credit_reservation_id=credit_reservation_id,
        byok_config=byok_config,
        byok_configs=byok_configs,
        region=region,
        settings=settings,
        broadcast_destinations=broadcast_destinations,
        endpoint_candidates=endpoint_candidates,
        idempotent_replay=idempotent_replay,
        custom_model=None,
        stage_d_reason_override=stage_d_reason,
        async_request=request, async_body=body,
        async_federated=bool(workspace.federated_home or api_key.federated_home),
        async_effective_at=pricing_effective_at,
    )
    if peanut_ack is not None:
        reply["data"]["invocation_nonce"] = authorization.invocation_nonce
        reply["peanut_open_v1"] = peanut_ack
    if body.model == _provider_contracts.PEANUT_ID and body.peanut_open_ms is not None:
        # Distinguish an accepted opening from a gateway merely offering it.
        # No request, credential, workspace or authorization identifiers.
        path = "combined" if peanut_ack is not None else "separate"
        if authorization.fastpath_envelope is not None:
            path = "leased"
        logger.info("peanut.opening path=%s", path)
    return reply


def _workspace_origin_candidates(
    workspace: Workspace, api_key: ApiKey, settings: Settings,
    candidates: list[tuple[Model, ModelEndpoint]], *, replay: bool = False,
) -> list[tuple[Model, ModelEndpoint]]:
    policy = workspace.origin_policy
    peer_checks = settings.workspace_origin_peer_checks_enabled or policy != "unrestricted"
    if peer_checks and (workspace.federated_home or api_key.federated_home) and candidates:
        # A shadow can be older than a settings change. All-US routes satisfy
        # both restrictions; for other routes consult the authoritative plane.
        us_only = eligible_candidates("us", candidates)
        if len(us_only) != len(candidates) and isinstance(policy, str) and policy in POLICIES:
            home, token = settings.federation_home_base_url, settings.federation_home_token
            if home and token:
                try:
                    record = _federation_client(home, token).resolve(api_key.lookup_hash)
                except FederationUnavailable:
                    record = {}
                if record is None or (record and (
                    record.get("workspace_id") != workspace.id
                    or record.get("lookup_hash") != api_key.lookup_hash
                    or record.get("disabled") or record.get("workspace_billing_paused")
                )):
                    raise api_error(403, "Workspace authorization is unavailable", ErrorType.FORBIDDEN)
                # An unreachable or older home cannot prove a permissive policy.
                value = record.get("workspace_origin_policy", "us")
                policy = value if isinstance(value, str) else ""
            else:
                policy = "us"
    if policy == "unrestricted":
        return candidates
    allowed = eligible_candidates(policy, candidates)
    if not allowed or (replay and len(allowed) != len(candidates)):
        raise api_error(
            403, "Workspace origin policy requires a permitted model developer and serving company",
            ErrorType.FORBIDDEN,
        )
    return allowed


def _gateway_validate_sync(
    request: Request,
    body: GatewayValidateRequest,
    settings: Settings,
) -> dict[str, Any]:
    require_internal_gateway(request, settings)
    api_key = _api_key_for_gateway_lookup(
        api_key_hash=body.api_key_hash,
        api_key_lookup_hash=body.api_key_lookup_hash,
    )
    if api_key is None or api_key.disabled or is_api_key_expired(api_key.expires_at):
        raise api_error(401, "Invalid API key", ErrorType.INVALID_API_KEY)
    _assert_gateway_key_scope(api_key)
    if (
        low_cost_only(api_key)
        and body.route_type is not None
        and body.route_type not in LOW_COST_ALLOWED_ROUTE_TYPES
    ):
        raise low_cost_scope_error(control_origin=request_control_origin(request, settings))
    workspace = STORE.get_workspace(api_key.workspace_id)
    if workspace is None or workspace.id != api_key.workspace_id:
        raise api_error(403, "Workspace is unavailable", ErrorType.FORBIDDEN)
    assert_workspace_billing_active(workspace)
    from trusted_router.services.gateway_contract_warnings import report_gateway_contract_rejection

    # The gateway's lenience probe carries the refusal a strict parse would
    # return. A lenient key drops that parameter and serves the request, so
    # the probe is not a refusal. Any other report, from a lenient key or not,
    # is a request that did fail.
    if not (body.lenience_probe and api_key.lenient):
        report_gateway_contract_rejection(
            body.contract_rejection,
            route=body.route_type,
            workspace_id=workspace.id,
            credential_id=api_key.hash,
        )
    return {
        "data": {
            "workspace_id": workspace.id,
            "api_key_hash": api_key.hash,
            "route_type": body.route_type,
            # The gateway asks only when a strict parse would refuse the
            # request, then drops the offending parameters if this is true.
            "lenient": bool(api_key.lenient),
        }
    }


def _gateway_key_info_sync(
    request: Request,
    body: GatewayValidateRequest,
    settings: Settings,
) -> dict[str, Any]:
    """Key self-introspection for the enclave: the /v1/key passthrough.

    The enclave NEVER forwards the raw bearer to the control plane (the
    attested contract; authorize sends a lookup hash) — so agent budget
    reads come through here keyed by the same lookup hash + internal
    token. Deliberately no billing-pause gate: reading your own limits
    while paused is a harmless, useful read."""
    require_internal_gateway(request, settings)
    api_key = _api_key_for_gateway_lookup(
        api_key_hash=body.api_key_hash,
        api_key_lookup_hash=body.api_key_lookup_hash,
    )
    if api_key is None or api_key.disabled or is_api_key_expired(api_key.expires_at):
        raise api_error(401, "Invalid API key", ErrorType.INVALID_API_KEY)
    _assert_gateway_key_scope(api_key)
    workspace = STORE.get_workspace_for_owner_check(api_key.workspace_id)
    if workspace is None or workspace.id != api_key.workspace_id or batch_marked(workspace):
        raise api_error(403, "Workspace is unavailable", ErrorType.FORBIDDEN)
    from trusted_router.routes.keys import self_key_shape

    return {"data": self_key_shape(api_key)}


def register_fal_primary_402_route(router: APIRouter) -> None:
    @router.post("/internal/gateway/fal-primary-402")
    def fal_primary_402(
        request: Request, body: managed_key_cutovers.FalPaymentRequired, settings: SettingsDep,
    ) -> dict[str, str | bool]:
        require_internal_gateway(request, settings)
        try:
            managed_key_cutovers.record_fal_402(settings, STORE, body)
        except ValueError:
            raise api_error(403, "Not an enrolled fal primary attempt", ErrorType.FORBIDDEN) from None
        return {"accepted": True, "generation": body.primary_generation}


def register_managed_key_funding_routes(router: APIRouter) -> None:
    @router.post("/internal/gateway/managed-key-funding-event")
    async def managed_key_funding_event(
        request: Request, body: managed_key_cutovers.Delivery, settings: SettingsDep,
    ) -> dict[str, str | bool]:
        require_internal_gateway(request, settings)
        try:
            provider, generation = await run_in_threadpool(managed_key_cutovers.accept, settings, STORE, body)
        except ValueError:
            raise api_error(403, "Funding event not accepted", ErrorType.FORBIDDEN) from None
        return {"accepted": True, "provider": provider, "generation": generation}


def register(router: APIRouter) -> None:
    # Every handler below does synchronous storage IO. They run it via
    # run_in_threadpool so a slow/contended transaction on one request never
    # blocks the shared event loop for all others.
    #
    # These share AnyIO's default worker pool (40 tokens) with FastAPI's other
    # sync dependencies — deliberately, NOT a dedicated CapacityLimiter. Cloud
    # Run defaults to concurrency 8 (scripts/deploy/_lib.sh; also explicitly
    # set in scripts/deploy/internal_surface.sh), so at most ~8 request
    # offloads are ever in flight per instance (far under 40); load scales out
    # across instances, not up per-instance, and prod inference never touches
    # this service (it goes through the enclave). Give gateway storage its own
    # limiter only if TR_CLOUD_RUN_CONCURRENCY is raised toward the pool size.
    # Optional post-reply mirrors use their own bounded executor because
    # completed replies no longer consume Cloud Run request slots.
    @router.post("/internal/gateway/validate")
    async def gateway_validate(
        request: Request,
        body: GatewayValidateRequest,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        return await run_in_threadpool(_gateway_validate_sync, request, body, settings)

    @router.post("/internal/gateway/key")
    async def gateway_key_info(
        request: Request,
        body: GatewayValidateRequest,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        return await run_in_threadpool(_gateway_key_info_sync, request, body, settings)


    @router.post("/internal/gateway/authorize", responses={200: {"model": GatewayAuthorizeResponse}})
    async def gateway_authorize(
        request: Request,
        body: GatewayAuthorizeRequest,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        reply = await authorize_gateway(request, body, settings)
        if settings.managed_key_generations:
            cutovers = await run_in_threadpool(managed_key_cutovers.decisions, settings, STORE, reply["data"])
            if cutovers:
                reply = {**reply, "data": {**reply["data"], "managed_key_cutovers": cutovers}}
        return reply

    @router.post("/internal/gateway/heartbeat")
    async def gateway_heartbeat(
        request: Request,
        body: GatewayHeartbeatRequest,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        return await heartbeat_gateway(request, body, settings)

    @router.get("/internal/gateway/authorizations/{authorization_id}/disposition")
    async def gateway_disposition(
        request: Request,
        authorization_id: str,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        return await gateway_authorization_disposition(
            request,
            authorization_id,
            settings,
        )

    @router.get(
        "/internal/gateway/authorizations/by-gateway-request-id/{gateway_request_id}"
    )
    async def gateway_evidence_lookup(
        request: Request,
        gateway_request_id: str,
        settings: SettingsDep,
    ) -> JSONResponse:
        return await gateway_authorization_by_gateway_request_id(
            request,
            gateway_request_id,
            settings,
        )

    @router.post("/internal/gateway/spend-lease/register-boot")
    async def gateway_boot_register(
        request: Request,
        body: GatewayBootRegistrationRequest,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        return await run_in_threadpool(
            _register_gateway_boot_sync,
            request,
            body,
            settings,
        )

    from trusted_router.routes.settlements import AsyncSettlementRoute

    legacy_route_class = router.route_class
    router.route_class = AsyncSettlementRoute

    @router.post("/internal/gateway/settle", responses={200: {"model": GatewaySettleResponse}})
    async def gateway_settle(
        request: Request,
        body: GatewaySettleRequest,
        settings: SettingsDep,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        return await settle_gateway(request, body, settings, background_tasks)

    @router.post("/internal/gateway/refund")
    async def gateway_refund(
        request: Request,
        body: GatewaySettleRequest,
        settings: SettingsDep,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        return await refund_gateway(request, body, settings, background_tasks)

    router.route_class = legacy_route_class

    @router.post("/internal/gateway/settle-outbox/drain")
    async def gateway_settle_outbox_drain(
        request: Request,
        settings: SettingsDep,
        background_tasks: BackgroundTasks,
        limit: int = 100,
    ) -> dict[str, Any]:
        require_internal_gateway(request, settings)
        unleased: list[ReapPassResult] = []
        result = await run_in_threadpool(
            drain_settle_outbox,
            limit,
            reap_snapshot_booking_enabled=settings.reap_snapshot_booking_enabled,
            on_reaped=unleased.append,
            **({"settings": settings} if settings.settle_outbox_fast_drain_enabled else {}),
        )
        # Run the leased-row reconcile in a worker thread after the response is
        # sent, outside the 300 s request deadline. Safe because the service
        # runs with CPU always on (--no-cpu-throttling in scripts/deploy/rollout.sh).
        background_tasks.add_task(
            reconcile_expired_leases, settings, unleased=unleased[0] if unleased else None,
        )
        # Cloud Scheduler drives this on a cadence; the heartbeat makes that
        # cadence visible on /fleet so a silently-dead scheduler is seen.
        await run_in_threadpool(record_heartbeat, "job:settle-outbox-drain", settings=settings)
        return result

    @router.post("/internal/gateway/receipt-keys/collect")
    async def gateway_receipt_keys_collect(
        request: Request,
        settings: SettingsDep,
    ) -> dict[str, int]:
        """Cloud Scheduler pass for the append-only receipt-key log."""

        require_internal_gateway(request, settings)
        result = await run_in_threadpool(collect_receipt_keys, settings)
        if int(result.get("errors", 0)):
            logger.error(
                "receipt_key.collection_incomplete",
                extra={key: int(value) for key, value in result.items()},
            )
            raise api_error(
                503,
                "Receipt-key collection is incomplete",
                ErrorType.SERVICE_UNAVAILABLE,
            )
        await run_in_threadpool(
            record_heartbeat,
            "job:receipt-key-collector",
            settings=settings,
        )
        return result

    @router.post("/internal/gateway/home-settlement/drain")
    async def gateway_home_settlement_drain(
        request: Request,
        settings: SettingsDep,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Run one forwarding pass of recorded debt to the home plane.

        The in-process scheduler drives this on its own; the endpoint is the
        operator's lever for "drain it NOW" (after a home outage clears) and
        the observability surface (the returned counts are the backlog
        story: forwarded / dead_lettered / clamped / outage).
        """
        require_internal_gateway(request, settings)
        from trusted_router.services.home_settlement import drain_home_settlements

        return {
            "data": await run_in_threadpool(lambda: drain_home_settlements(settings, limit=limit))
        }

    @router.post("/internal/gateway/deferred/reap")
    async def gateway_deferred_reap(
        request: Request,
        settings: SettingsDep,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Reclaim deferred authorizations whose settle never arrived.

        A reaper that exists but is never run is the same as no reaper: each
        abandoned authorization (the enclave dying between authorize and
        settle — every deploy) leaks its estimate into the outstanding
        counter until the workspace hits the cap and 402s forever. This
        endpoint is the operator's lever today and the scheduler's target
        when the forwarder increment wires periodic passes.
        """
        require_internal_gateway(request, settings)
        reap = getattr(STORE, "reap_expired_deferred_authorizations", None)
        if reap is None:
            raise api_error(
                501,
                "This plane's store has no deferred-settlement reaper",
                ErrorType.ENDPOINT_NOT_SUPPORTED,
            )
        return {"data": await run_in_threadpool(lambda: reap(limit=limit))}


def _gateway_authorize_metadata(
    body: GatewayAuthorizeRequest, *, boot_kid: str | None = None,
) -> tuple[Any, Any, dict[str, Any] | None, Any]:
    # Preserve hash-first lookup. When both selectors resolve, require agreement.
    # Enclaves send lookup hashes; Spanner can hydrate that entire chain at once.
    resolve = getattr(STORE, "gateway_api_key_auth_context", None)
    if not body.api_key_hash and body.api_key_lookup_hash and callable(resolve):
        context = resolve(body.api_key_lookup_hash, boot_kid=boot_kid)
        api_key = context.api_key if context is not None else None
        if api_key is not None and api_key.lookup_hash != body.api_key_lookup_hash:
            raise api_error(401, "Invalid API key", ErrorType.INVALID_API_KEY)
        if context is not None and context.workspace is not None and (
            context.workspace.id != context.api_key.workspace_id or batch_marked(context.workspace)
        ):
            raise api_error(403, "Workspace is unavailable", ErrorType.FORBIDDEN)
        if api_key is not None and not getattr(api_key, "federated_home", ""):
            return api_key, context, context.byok_rows, context
        # Home revalidation may replace the key AND the shadow workspace.
        # Read the workspace after that refresh, exactly as the old path did.
        api_key = _federated_key_still_valid(api_key, body.api_key_lookup_hash)
        if context is not None and api_key is not None and api_key.workspace_id == context.api_key.workspace_id:
            # Federation can refresh workspace billing state, but credentials
            # remain local. Reuse them only for the same canonical workspace.
            return api_key, None, context.byok_rows, context
        # The boot row is independent of any refreshed workspace mapping.
        return api_key, None, None, context
    else:
        api_key = _api_key_for_gateway_authorization(body)
    return api_key, None, None, None


def _api_key_for_gateway_authorization(body: GatewayAuthorizeRequest) -> Any | None:
    return _api_key_for_gateway_lookup(
        api_key_hash=body.api_key_hash,
        api_key_lookup_hash=body.api_key_lookup_hash,
    )


def _gateway_idempotency_key(request: Request, body: GatewayAuthorizeRequest) -> str | None:
    raw = body.idempotency_key or request.headers.get("idempotency-key")
    if raw is None:
        return None
    key = raw.strip()
    if not key:
        return None
    if len(key) > 256:
        raise api_error(400, "idempotency-key is too long", ErrorType.BAD_REQUEST)
    return key


# The shape of the key the enclave mints when the caller sent none
# (enclave-go internal/trustedrouter authorizationIdempotencyKey).
_GATEWAY_MINTED_IDEMPOTENCY_KEY = re.compile(r"tr-gateway-[0-9a-f]{32}")


def idempotency_key_source(
    body: GatewayAuthorizeRequest,
    presented_key: str | None,
    *,
    boot_verified: bool,
    capability_declared: bool,
) -> Literal["gateway", "client", "legacy"]:
    """Who chose this authorize's idempotency key, as far as the router can tell.

    ``gateway`` only when the enclave says it minted the key, the presented
    key has the minted shape, the request's boot signature verified, and that
    boot declared ``capabilities.idempotency_key_source`` at registration: a
    boot that never declared the mark cannot have its key treated as
    unkeyed on the strength of a body field alone. ``client`` when the
    enclave says the caller sent the key. Anything else (absent, a value this
    router does not know, or a ``gateway`` claim that fails a check) is
    ``legacy``: today's treatment. Only ``gateway`` may ever be treated as
    unkeyed, and nothing consumes the result yet. The field is outside the
    idempotency fingerprint, so this never changes a replay.
    """
    raw = body.idempotency_key_source
    if raw == "gateway":
        if (
            boot_verified
            and capability_declared
            and presented_key is not None
            and _GATEWAY_MINTED_IDEMPOTENCY_KEY.fullmatch(presented_key) is not None
        ):
            return "gateway"
        return "legacy"
    if raw == "client":
        return "client"
    return "legacy"


def _observe_idempotency_key_source(
    request: Request,
    body: GatewayAuthorizeRequest,
    presented_key: str | None,
    boot_context: dict[str, Any],
) -> None:
    """An observation: the source split per boot image, nothing it does
    reaches the response. Logs categories and the image digest only, never
    the key, its raw source value, or any request content."""
    try:
        boot_verified = bool(boot_context.get("boot_verified"))
        capability_declared = bool(boot_context.get("idempotency_key_source_declared"))
        source = idempotency_key_source(
            body,
            presented_key,
            boot_verified=boot_verified,
            capability_declared=capability_declared,
        )
        raw = body.idempotency_key_source
        declared = "absent" if raw is None else raw if raw in {"gateway", "client"} else "other"
        image_digest = str(boot_context.get("image_digest") or "") if boot_verified else ""
        logger.info(
            "gateway.idempotency_key_source source=%s declared=%s image_digest=%s",
            source,
            declared,
            _log_value(image_digest or "-"),
        )
        if declared == "gateway" and source != "gateway":
            if (
                presented_key is None
                or _GATEWAY_MINTED_IDEMPOTENCY_KEY.fullmatch(presented_key) is None
            ):
                reason = "key_shape"
            elif not boot_verified:
                reason = "boot_unverified"
            else:
                reason = "capability_undeclared"
            logger.warning(
                "gateway.idempotency_key_source_mismatch reason=%s image_digest=%s request_id=%s",
                reason,
                _log_value(image_digest or "-"),
                getattr(request.state, "request_id", None),
            )
    except Exception:  # noqa: BLE001 - an observation must not change the response
        return


def _video_allowed_providers_header(
    request: Request, route_type: str | None, *, validate_catalog: bool = True,
) -> frozenset[str] | None:
    """Parse enclave-derived execution constraints without changing request identity."""
    values = request.headers.getlist("X-Quill-Video-Allowed-Providers")
    if not values:
        return None
    if route_type != "videos" or len(values) != 1 or len(values[0]) > 4096:
        raise api_error(400, "Invalid X-Quill-Video-Allowed-Providers header", ErrorType.BAD_REQUEST)
    providers = [value.strip(" \t") for value in values[0].split(",")]
    if (
        not 1 <= len(providers) <= 64
        or len(set(providers)) != len(providers)
        or any(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", provider) is None
               or (validate_catalog and provider not in PROVIDERS) for provider in providers)
    ):
        raise api_error(400, "Invalid X-Quill-Video-Allowed-Providers header", ErrorType.BAD_REQUEST)
    return frozenset(providers)


def _gateway_authorize_body(body: GatewayAuthorizeRequest) -> tuple[dict[str, Any], Any]:
    """Canonical request metadata shared by authorization and replay lookup."""
    body_dict = body.model_dump(exclude_none=True)
    # The invocation nonce distinguishes enclave invocations, not logical
    # idempotency. A fresh invocation with the same public idempotency key must
    # replay the original nonce rather than mismatch the stored fingerprint.
    body_dict.pop("invocation_nonce", None)
    # Preserve pre-web-search idempotency fingerprints byte-for-byte for every
    # ordinary request. A nonzero hosted-tool reservation remains fingerprinted.
    if not body.additional_cost_reservation_microdollars:
        body_dict.pop("additional_cost_reservation_microdollars", None)
    if not body.inference_receipt:
        # Keep pre-receipt idempotency fingerprints stable for ordinary calls.
        body_dict.pop("inference_receipt", None)
    try:
        if body.tags is not None:
            body_dict["tags"] = validate_tags(body.tags)
        else:
            body_dict.pop("tags", None)
    except InvalidTags as exc:
        raise api_error(400, str(exc), ErrorType.INVALID_TAGS) from exc
    try:
        attribution = validate_request_attribution(
            user=body.user,
            session_id=body.session_id,
            trace=body.trace,
            app=body.app,
            http_referer=body.http_referer,
            app_categories=body.app_categories,
        )
    except InvalidAttribution as exc:
        raise api_error(400, str(exc), ErrorType.INVALID_REQUEST_METADATA) from exc
    for key in ("user", "session_id", "trace", "app", "http_referer", "app_categories"):
        body_dict.pop(key, None)
    body_dict.update(attribution.body_fields())
    return body_dict, attribution


def _gateway_authorize_fingerprint(
    *,
    workspace_id: str,
    key_hash: str,
    body: dict[str, Any],
    idempotency_key: str | None = None,
    legacy_video: bool = False,
) -> str:
    # Standard idempotency semantics: the key can replay the same logical
    # request, but a caller cannot reuse it for a different request body.
    # Keep dynamic catalog/routing output out of this fingerprint so a replay
    # across a deploy can still recover the original authorization record.
    material = {
        key: value
        for key, value in body.items()
        if key
        not in {
            "api_key_hash",
            "api_key_lookup_hash",
            "idempotency_key",
            # Excluded from model_dump already; a backstop so a dump path
            # that forgets exclude=True still cannot fork a fingerprint.
            "idempotency_key_source",
            "spend_lease_admission",
        }
    }
    if body.get("route_type") == "videos" and not legacy_video:
        # The enclave HMAC binds the logical request. These values describe
        # execution and can change when eligible providers change on rollout.
        for dynamic_key in (
            "video_resolution", "max_tokens", "max_output_tokens", "max_completion_tokens",
            "additional_cost_reservation_microdollars", "region",
        ):
            material.pop(dynamic_key, None)
    if _is_native_batch_idempotency_key(idempotency_key):
        # One encrypted Batch object is claimed across regions and rolling
        # enclave revisions. These fields are gateway estimates or execution
        # locality, not customer request identity. Keeping them in the hash can
        # turn a lost authorize response into an unrecoverable cross-region 409
        # and leave its hold live until TTL.
        for dynamic_key in {"region", "estimated_input_tokens", "max_output_tokens"}:
            material.pop(dynamic_key, None)
    material["workspace_id"] = workspace_id
    material["key_hash"] = key_hash
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _video_cross_region_replay_matches(
    authorization: Any,
    workspace_id: str,
    key_hash: str,
    body: dict[str, Any],
    idempotency_key: str | None,
) -> bool:
    """Recover a video's original hold without changing persisted fingerprints.

    Video content/options are HMAC-bound by the enclave. Execution region,
    resolution, token limits and quotes may change; caller policy stays bound.
    Legacy hashes are checked exactly against reconstructed execution values,
    never accepted merely because the stored model or caller scope matches.
    """
    if (
        authorization is None
        or body.get("route_type") != "videos"
        or not body.get("request_fingerprint")
        or not idempotency_key
        or authorization.workspace_id != workspace_id
        or authorization.key_hash != key_hash
        or authorization.idempotency_key != idempotency_key
    ):
        return False
    def matches(candidate: dict[str, Any], *, legacy: bool = False) -> bool:
        return authorization.idempotency_fingerprint == _gateway_authorize_fingerprint(
            workspace_id=workspace_id, key_hash=key_hash,
            body=candidate, idempotency_key=idempotency_key, legacy_video=legacy,
        )

    original = {**body, "region": authorization.region}
    omitted_region = dict(body)
    omitted_region.pop("region", None)
    originals = (body, original, omitted_region)
    if any(matches(candidate) or matches(candidate, legacy=True) for candidate in originals):
        return True

    snapshot = getattr(authorization, "video_pricing_snapshot", None)
    try:
        frozen = json.loads(snapshot) if snapshot else {}
        # Before token billing, enclaves sent the fixed-price sentinel 1.
        limit = frozen.get("output_token_limit", 1)
        resolution = frozen.get("video_tariff_resolution")
    except (TypeError, ValueError, AttributeError):
        return False
    if type(limit) is not int or limit < 1 or resolution not in {None, "480p", "720p", "1080p"}:
        return False
    token_fields = ("max_tokens", "max_output_tokens", "max_completion_tokens")
    # Old enclaves used one or multiple aliases with the same effective limit.
    # Try absent/frozen/current values per alias to also preserve unchanged
    # redundant aliases. This bounded comparison covers main and the earlier
    # resolution-excluding hash without storing or rewriting request content.
    choices = [tuple(dict.fromkeys((None, limit, body.get(field)))) for field in token_fields]
    for candidate in originals:
        for values in product(*choices):
            legacy_body = {k: v for k, v in candidate.items() if k not in token_fields}
            legacy_body.pop("additional_cost_reservation_microdollars", None)
            legacy_body.update({k: v for k, v in zip(token_fields, values, strict=True) if v is not None})
            for old_resolution in (None, resolution):
                legacy_body.pop("video_resolution", None)
                if old_resolution is not None:
                    legacy_body["video_resolution"] = old_resolution
                if matches(legacy_body, legacy=True):
                    return True
    return False


#: The key of one item of a batch job: the job's id and the item's index. It
#: is compared as every key is stored, without white space around it.
_BATCH_ITEM_IDEMPOTENCY_KEY = re.compile(r"tr-batch:batch_[0-9a-f]{32}:(?:0|[1-9][0-9]{0,8})")


def _is_batch_item(body: dict[str, Any], idempotency_key: str | None) -> bool:
    """Whether the request can be a batch item: it has the key of one, and is
    no video, which has a rule of its own."""
    return (
        _BATCH_ITEM_IDEMPOTENCY_KEY.fullmatch(idempotency_key or "") is not None
        and body.get("route_type") != "videos"
    )


def _batch_item_replay_matches(
    authorization: Any,
    workspace_id: str,
    key_hash: str,
    body: dict[str, Any],
    idempotency_key: str | None,
) -> bool:
    """Recover a batch item's original hold from another gateway region.

    When the gateway that runs a batch job stops, another one goes on with it,
    maybe in another region, and authorizes the items that have no stored
    answer again. The region says where an item runs, not what was asked for.
    So of the fields that a fingerprint covers it alone may differ: this
    request, from the region of the original, must have the fingerprint that
    is stored. Stored fingerprints do not change.

    This decides nothing about where a model may run. Where a request's routes
    are chosen before its key is looked for, an item whose model the new region
    cannot serve is refused there, as every request is. Of the routes the item
    was authorized for it is offered only those that the regional rules for a
    new request allow there (available_from_gateway), and no other one
    (_authorization_endpoint_candidates). When none is left its hold stays for
    an attempt that may have one.
    """
    if (
        authorization is None
        or not _is_batch_item(body, idempotency_key)
        or authorization.workspace_id != workspace_id
        or authorization.key_hash != key_hash
        or authorization.idempotency_key != idempotency_key
    ):
        return False
    return authorization.idempotency_fingerprint == _gateway_authorize_fingerprint(
        workspace_id=workspace_id, key_hash=key_hash,
        body={**body, "region": authorization.region}, idempotency_key=idempotency_key,
    )


def _new_gateway_authorization_id() -> str:
    """One fresh authorization id (same shape the typed store mints)."""
    return f"gwa-{uuid.uuid4().hex}"


def _authorization_endpoint_candidates(
    authorization: Any,
    fallback: list[tuple[Model, ModelEndpoint]],
    *,
    privacy_requirements: frozenset[int] = frozenset(),
    video_replay: bool = False,
    measured_privacy_pool: bool = False,
    input_modalities: frozenset[str] = frozenset(),
    available: Callable[[ModelEndpoint], bool] | None = None,
) -> list[tuple[Model, ModelEndpoint]]:
    user_model_pair = _authorized_user_model_pair(authorization)
    if user_model_pair is not None:
        return [user_model_pair]
    candidates: list[tuple[Model, ModelEndpoint]] = []
    endpoint_ids = authorization.candidate_endpoint_ids or []
    if not endpoint_ids and authorization.endpoint_id:
        endpoint_ids = [authorization.endpoint_id]
    privacy_excluded = False
    modality_excluded = False
    for endpoint_id in endpoint_ids:
        endpoint = (
            featherless_on_demand.frozen(authorization, endpoint_id)
            if endpoint_id.startswith(featherless_on_demand.PREFIX) else _endpoint_for_id_compat(endpoint_id)
        )
        if video_replay:
            # Recovery grants no dispatch authority. A catalog removal or
            # changed privacy posture cannot hide the stored job/hold. Rebuild
            # identifiers from the frozen route ID when its catalog row is gone;
            # no current candidate or tariff may be substituted for that route.
            if endpoint is None:
                model_id, _, provider_usage = endpoint_id.rpartition("@")
                provider, _, usage = provider_usage.partition("/")
                endpoint = ModelEndpoint(
                    id=endpoint_id, model_id=model_id, provider=provider,
                    usage_type="BYOK" if usage == "byok" else "Credits",
                )
            replay_model = MODELS.get(endpoint.model_id) or Model(
                id=endpoint.model_id, name=endpoint.model_id,
                provider=endpoint.provider, context_length=0, supports_video=True,
            )
            candidates.append((replay_model, endpoint))
            continue
        if endpoint is None:
            continue
        # A retired id can stand for a route with an id of its own. The
        # authorization does not hold that one.
        if available is not None and not (endpoint.id == endpoint_id and available(endpoint)):
            continue
        # A replay never restores a route the request's privacy floor now
        # excludes.
        if (measured_privacy_pool and not gateway_supports_floor(endpoint, privacy_requirements)) or not all(
            endpoint_meets_privacy_requirement(endpoint, requirement)
            for requirement in privacy_requirements
        ):
            privacy_excluded = True
            continue
        model = _model_for_authorized_endpoint(endpoint)
        if model is None:
            continue
        if not endpoint_supports_input_modalities(endpoint, input_modalities):
            modality_excluded = True
            continue
        candidates.append((model, endpoint))
    if not candidates and modality_excluded:
        raise api_error(
            409,
            "This authorization's routes no longer support the requested input modalities; "
            "retry with a new idempotency key",
            ErrorType.BAD_REQUEST,
        )
    if not candidates and privacy_excluded:
        # Settlement and refund accept only routes this authorization holds,
        # so it cannot hand out the freshly filtered ones.
        raise api_error(
            409,
            "This authorization's routes no longer meet the requested privacy floor; "
            "retry with a new idempotency key",
            ErrorType.BAD_REQUEST,
        )
    if not candidates and available is not None:
        # An item from another region gets no route in place of its own, also
        # when the catalog has dropped them all: settlement takes only routes
        # that the authorization holds. The hold stays for an attempt that may
        # have one of them.
        raise api_error(
            400,
            "This authorization's routes are not available from this gateway's region",
            ErrorType.PROVIDER_NOT_SUPPORTED,
        )
    if not candidates:
        from trusted_router.catalog_registry import HELD_CHAT_SETTLEMENT_ROUTES

        if any(endpoint_id in HELD_CHAT_SETTLEMENT_ROUTES for endpoint_id in endpoint_ids):
            # Settlement and refund accept only the routes this authorization
            # holds, so a replay must not hand out a different one.
            raise api_error(
                409,
                "This authorization's routes are on hold; retry with a new idempotency key",
                ErrorType.BAD_REQUEST,
            )
    return candidates or fallback


def _broadcast_destinations_for_authorize(workspace_id: str) -> list[Any]:
    """Skip the destination-index RPC briefly after an observed empty result."""
    now = time.monotonic()
    with _BROADCAST_EMPTY_CACHE_LOCK:
        expires_at = _BROADCAST_EMPTY_CACHE.get(workspace_id)
        if expires_at is not None:
            if now < expires_at:
                _BROADCAST_EMPTY_CACHE.move_to_end(workspace_id)
                return []
            del _BROADCAST_EMPTY_CACHE[workspace_id]

    destinations = STORE.list_broadcast_destinations(workspace_id)
    with _BROADCAST_EMPTY_CACHE_LOCK:
        if destinations:
            # Positive results are deliberately uncached: destination changes
            # must take effect on the next authorize. A newly-created first
            # destination can be hidden only by a previously cached empty result,
            # delaying response metadata and native-batch eligibility by at most
            # this cache's 60-second TTL.
            _BROADCAST_EMPTY_CACHE.pop(workspace_id, None)
        else:
            _BROADCAST_EMPTY_CACHE[workspace_id] = now + _BROADCAST_EMPTY_CACHE_TTL_SECONDS
            _BROADCAST_EMPTY_CACHE.move_to_end(workspace_id)
            while len(_BROADCAST_EMPTY_CACHE) > _BROADCAST_EMPTY_CACHE_MAX_ENTRIES:
                _BROADCAST_EMPTY_CACHE.popitem(last=False)
    return destinations


class _OpenAIResponseFields(TypedDict, total=False):
    openai_safety_identifier: str


def _openai_response_fields(
    request: Request, key: ApiKey, workspace: Workspace, candidates: list[tuple[Model, ModelEndpoint]],
) -> _OpenAIResponseFields:
    if request.headers.getlist("x-tr-openai-safety") != ["v1"] or not any(
        endpoint.provider == "openai" for _, endpoint in candidates
    ):
        return {}
    peer_digest = valid_digest(key.federated_openai_safety_identifier) if key.federated_home else ""
    return {"openai_safety_identifier": peer_digest or owner_digest(
        key.creator_user_id or workspace.owner_user_id, workspace.id
    )}


def _gateway_authorize_response(
    *,
    authorization: Any,
    workspace_id: str,
    openai_safety_identifier: str = "",
    key_hash: str,
    model: Model,
    endpoint: ModelEndpoint,
    requested_model_id: str,
    model_usage_type: UsageType,
    limit_usage_type: UsageType,
    estimate: int,
    credit_reservation_id: str | None,
    byok_config: Any | None,
    byok_configs: dict[str, Any] | None = None,
    region: str,
    settings: Settings,
    broadcast_destinations: list[dict[str, Any]],
    endpoint_candidates: list[tuple[Model, ModelEndpoint]],
    idempotent_replay: bool,
    custom_model: Any | None,
    stage_d_reason_override: str | None = None,
    async_request: Request | None = None,
    async_body: GatewayAuthorizeRequest | None = None,
    async_federated: bool = False,
    async_effective_at: dt.datetime | None = None,
) -> dict[str, Any]:
    """Compose the authorization response with a prospective generation identity.

    data.generation_id is recorded when the authorization reaches settled or
    reaped_snapshot (Stage D heartbeat snapshot booking). It is never recorded
    for refunded authorizations, including refunding reaps, even though an
    authorize replay returns the same prospective ID. Consumers must check the
    terminal authorization disposition before expecting a generation.
    """
    if settings.speculative_provider_shadow_enabled:
        from trusted_router.services import speculation_shadow
        with speculation_shadow.isolate("authorized"):
            speculation_shadow.authorized(authorization, tuple(candidate.id for _, candidate in endpoint_candidates[:16]), idempotent_replay,
                                          (endpoint.id, endpoint.provider, endpoint.upstream_id or model.id, region))
    stage_d = _gateway_stage_d_payload(
        authorization,
        reason_override=stage_d_reason_override,
    )
    response_model = (
        requested_model_id if requested_model_id in PRIVATE_PROXY_MODEL_TARGETS else None
    )
    upstream_model = endpoint.upstream_id or model.id
    provider_payload = _gateway_provider_route_payload(endpoint)
    video_resolution = (
        parse_pricing_snapshot(authorization.video_pricing_snapshot).get("video_tariff_resolution")
        if authorization.video_pricing_snapshot else None
    )
    async_additions: dict[str, Any] = {}
    if async_request is not None and async_request.headers.getlist("X-TR-Settlement-Mode") == ["async-v1"]:
        from trusted_router.services.async_settle import authorize_additions
        async_store = typed_billing_store(STORE)
        async_additions = authorize_additions(
            request=async_request, body=async_body, authorization=authorization,
            endpoints=[e for _, e in endpoint_candidates], settings=settings,
            typed=async_store is not None and getattr(async_store, "request_record_write_mode", "legacy") == "typed",
            federated=async_federated, replay=idempotent_replay, effective_at=async_effective_at,
        )
    if async_request is not None:
        leased_wire.authorized(
            authorization, header=async_request.headers.getlist("X-TR-Settlement-Mode") == ["async-v1"],
            replay=idempotent_replay, additions=async_additions,
        )
        try:
            _v2_authorize_hook(settings, async_request, async_body, authorization, async_additions,
                endpoint_candidates, async_federated, idempotent_replay)
        except Exception:  # noqa: S110 - observation entry cannot change committed authorization
            pass
    if authorization.workspace_id in settings.async_settle_shadow_workspace_ids and async_request is not None:
        try:
            shadow_runtime = getattr(async_request.app.state, "async_settle_shadow", None)
            if shadow_runtime is not None:
                shadow_runtime.authorize(authorization, async_additions, replay=idempotent_replay,
                    header=async_request.headers.getlist("X-TR-Settlement-Mode") == ["async-v1"],
                    route=async_body.route_type if async_body else None,
                    streamed=bool(async_body and async_body.stream), endpoints=[e for _, e in endpoint_candidates])
        except Exception:  # noqa: S110 - diagnostic failure cannot affect billing
            pass
    generation_id = generation_id_for_authorization(authorization.id)
    if not idempotent_replay and async_body is not None:
        provider_choice.record(
            generation_id, async_body.provider, (async_body.model_extra or {}).get("allow_fallbacks"),
            async_body.models, endpoint.provider, len({e.provider for _, e in endpoint_candidates}),
        )
    return {
        "data": {
            "authorization_id": authorization.id,
            "generation_id": generation_id,
            "workspace_id": workspace_id,
            "api_key_hash": key_hash,
            **({"openai_safety_identifier": openai_safety_identifier} if openai_safety_identifier else {}),
            "model": model.id,
            "upstream_model": upstream_model,
            "endpoint_id": endpoint.id,
            "provider": endpoint.provider,
            "provider_name": (PROVIDERS[endpoint.provider].name if endpoint.provider in PROVIDERS else endpoint.provider),
            "inference_location": inference_location_metadata(endpoint.provider, model.id),
            **provider_payload,
            "requested_model": requested_model_id,
            "response_model": response_model,
            "hide_public_metadata": response_model is not None,
            "usage_type": model_usage_type.value,
            "limit_usage_type": limit_usage_type.value,
            **money_pair("estimated_cost", estimate),
            "credit_reservation_id": credit_reservation_id,
            **_gateway_byok_payload(byok_config, workspace_id),
            "content_storage_enabled": False,
            "region": region,
            "regions": region_payload(settings),
            "broadcast_destinations": broadcast_destinations,
            "idempotent_replay": idempotent_replay,
            **(
                {"invocation_nonce": authorization.invocation_nonce}
                if idempotent_replay or async_additions.get("async_eligible")
                else {}
            ),
            "additional_cost_reservation_microdollars": (
                authorization.additional_cost_reservation_microdollars
            ),
            "receipt_fee_basis_points": authorization.receipt_fee_basis_points,
            **({"rampart_fee_basis_points": authorization.rampart_fee_basis_points}
               if authorization.rampart_fee_basis_points else {}),
            # Eligible requests bill the served endpoint's authorization-time
            # snapshot, including on retries after a catalog refresh.
            "candidate_cost_reporting": billing_pricing_snapshot(authorization) is not None,
            "request_metadata_version": REQUEST_METADATA_VERSION,
            "native_batch_eligible": authorization.native_batch_eligible,
            **({"video_token_billing": True} if authorization.video_pricing_snapshot else {}),
            **({"video_tariff_resolution": video_resolution} if video_resolution is not None else {}),
            **stage_d,
            **async_additions,
            "tags": dict(authorization.tags),
            # Keep the wire shape for rolling upgrades; never send creator data.
            "custom_model": None,
            "route_candidates": [
                _gateway_candidate_payload(
                    candidate_model,
                    candidate_endpoint,
                    workspace_id,
                    region,
                    byok_configs=byok_configs,
                )
                for candidate_model, candidate_endpoint in endpoint_candidates
            ],
        }
    }


def _fully_sponsored_stream(
    candidates: list[tuple[Model, ModelEndpoint]], at: dt.datetime | None,
) -> bool:
    # The enclave requires a positive spend ceiling before sending headers.
    # Use synchronous settlement only for a sponsored tariff, never merely
    # because a small paid request's estimate rounded down to zero.
    if len(candidates) != 1:
        return False
    _, ep = candidates[0]
    if (ep.provider, ep.model_id) not in SPONSORED_PROVIDER_MODELS or ep.id != f"{ep.model_id}@{ep.provider}/prepaid":
        return False
    price = endpoint_pricing_candidate(effective_endpoint(ep, at=at))
    return (
        price["request_fee_micro"] == 0
        and all(v == 0 for v in price["rates"].values())
        and bool(price["tiers"])
        and all(v == 0 for tier in price["tiers"] for v in tier["rates"].values())
    )


def _stage_d_eligibility_reason(
    *,
    eligibility_enabled: bool = False,
    workspace_id: str = "",
    pilot_workspace_ids: frozenset[str] = frozenset(),
    heartbeat_enabled: bool = True,
    boot_accepted: bool = False,
    heartbeat_declared: bool = False,
    require_heartbeat_declaration: bool = False,
    stream: bool | None,
    route_type: str | None,
    endpoint_candidates: list[tuple[Model, ModelEndpoint]],
    pricing_effective_at: dt.datetime | None = None,
    standard_endpoint_pricing: bool,
    service_tier: str | None,
    settlement_backend: bool,
) -> str:
    # Emergency kill (2026-09-03): with eligibility off no request is declared in
    # the Stage D cohort, so the enclave never sends a heartbeat and streaming
    # takes the synchronous path exactly as before Stage D.
    if not eligibility_enabled:
        return "stage_d_disabled"
    if pilot_workspace_ids and workspace_id not in pilot_workspace_ids:
        return "workspace_not_pilot"
    if not heartbeat_enabled:
        return "heartbeats_disabled"
    if not boot_accepted:
        return "boot_not_accepted"
    if require_heartbeat_declaration and not heartbeat_declared:
        # A verified boot does not prove the enclave heartbeats: one that
        # registered without heartbeats on would relay this stream with none.
        return "heartbeat_undeclared"
    if stream is not True:
        return "not_streaming"
    if route_type not in {"chat.completions", "responses"}:
        return "route"
    if not all(
        UsageType.for_endpoint(candidate_endpoint) == UsageType.CREDITS
        for _candidate_model, candidate_endpoint in endpoint_candidates
    ):
        return "mixed_usage_type"
    if not standard_endpoint_pricing or _fully_sponsored_stream(endpoint_candidates, pricing_effective_at):
        return "pricing_kind"
    if service_tier in {"priority", "auto"}:
        return "service_tier"
    if not settlement_backend:
        return "settlement_backend"
    return "ok"


def _gateway_stage_d_payload(
    authorization: GatewayAuthorization,
    *,
    reason_override: str | None = None,
) -> dict[str, Any]:
    billing_snapshot = billing_pricing_snapshot(authorization)
    billing_fields = (
        {"candidate_prices": billing_snapshot["candidates"], "cap_micro": int(authorization.estimated_microdollars)}
        if billing_snapshot is not None and authorization.stage_d_reason == ESTIMATED_USAGE_SNAPSHOT_REASON else {}
    )
    if reason_override is not None and reason_override != "ok":
        return {"stage_d": {"eligible": False, "reason": reason_override}, **billing_fields}
    snapshot = authorization.pricing_snapshot
    reason = reason_override or authorization.stage_d_reason or "settlement_backend"
    if snapshot is None or reason != "ok":
        return {"stage_d": {"eligible": False, "reason": reason}, **billing_fields}
    document = parse_pricing_snapshot(snapshot)
    cap_micro = int(authorization.estimated_microdollars)
    return {
        "stage_d": {"eligible": True, "reason": "ok"},
        "candidate_prices": document["candidates"],
        "cap_micro": cap_micro,
    }


#: GatewayAuthorization.settlement value for spend booked as debt to the home
#: plane's ledger. Mirrors storage_postgres._DEFERRED_HOME_SETTLEMENT; the
#: value is written by this module and read by the store, so it is declared in
#: both rather than importing a backend-specific module into the route.
_DEFERRED_HOME_SETTLEMENT = "deferred_home"
#: Settlement kinds written by the regional-quota and spend-lease pilots
#: (removed 2026-09). Their escrow lived in a ledger that no longer exists, so
#: no live settlement can book them; the reaper releases no counters for their
#: "RegionalCredits" holds. Every such reservation had expired before this
#: code shipped, so the refusal below is a tripwire, not a path.
_RETIRED_SETTLEMENTS = frozenset({"regional_lease", "spend_lease"})


def _deferred_settlement_applies(settings: Settings, api_key: Any) -> bool:
    """Whether this request may spend on credit at the home plane's ledger.

    Two conditions, both required. The plane must have deferred settlement
    switched on, and the key must be FEDERATED — a locally issued key whose
    balance lives here is simply out of money, and letting it run up debt at
    a home plane that has no account for it would be nonsense.
    """
    if not getattr(settings, "federation_deferred_settlement_enabled", False):
        return False
    return bool(getattr(api_key, "federated_home", ""))


def _deferred_expires_at(settings: Settings) -> str:
    """When the reaper may reclaim this authorization's admitted estimate.

    Without an expiry there is no reclaim, and an enclave that dies between
    authorize and settle — which every deploy causes — leaks its estimate into
    the outstanding counter permanently.
    """
    from trusted_router.spend_windows import utcnow

    ttl = int(getattr(settings, "federation_deferred_authorization_ttl_seconds", 7200))
    expires = utcnow() + dt.timedelta(seconds=max(60, ttl))
    return expires.isoformat().replace("+00:00", "Z")


#: The lease-headroom 503's message and wait (fastpath_lease_headroom_503).
#: A lease gives its unused allocation back only once it stops admitting
#: (idle for ten minutes, an hour old, or its workspace turned off: the
#: owner's TopUps, fastpath/internal/owner/shard.go), not as its holds
#: settle. Before that the headroom comes back as the workspace's own
#: synchronous holds settle or credit is added, so a retry may meet the
#: same answer. The enclave's authorize retry reads Retry-After as the
#: least wait between its attempts. Under the fast path nodes' floor no
#: lease is topped up either, so a workspace there can spend the rest of
#: its credit before a lease closes: it is answered the insufficient_credits
#: 402 instead (fastpath_lease_headroom_503_floor_micro,
#: _log_lease_under_floor).
LEASE_HEADROOM_MESSAGE = (
    "This workspace's credits are held by requests in flight; retry shortly."
)
LEASE_HEADROOM_RETRY_AFTER = "1"


def _lease_headroom_error(
    workspace: Any, *, reservation: int, estimate: int, key_id: str, request_id: str | None,
    trace_id: str = "-",
) -> Exception:
    """503 with Retry-After for a hold the balance covers but the headroom
    outside the fast path's leases does not
    (docs/design/fast-admission-and-batched-settlement.md section 4.4). Its
    type is service_unavailable, so the enclave's billing backoff, which
    remembers only an authorize 402 of type insufficient_credits, never
    caches it, and its authorize retry treats it as any 503.

    The line is the 503's only machine-readable mark: the billing 5xx deploy
    gate pairs it with the request log by trace_id, and the log-based
    counter trustedrouter_gateway_lease_headroom_503 counts it for the
    authorize-503 alert and the rate (scripts/deploy/gateway_reliability.sh).
    Its prefix, "INFO <logger> billing.lease_headroom_unavailable ", and
    "trace=<id>" are read by both, so a change to either is a change to them.

    An ExpectedHTTPException (QUILL-ROUTER-HX): the line and its counter are
    the signal, and the response is the same as api_error's, so Sentry's
    before_send drops the designed, retryable answer."""
    logger.info(
        "billing.lease_headroom_unavailable workspace_id=%s key_id=%s request_id=%s "
        "reserved_microdollars=%d estimated_microdollars=%d trace=%s",
        _log_value(workspace.id), _log_value(key_id), _log_value(request_id), reservation, estimate,
        _log_value(trace_id),
    )
    return expected_api_error(
        503,
        LEASE_HEADROOM_MESSAGE,
        ErrorType.SERVICE_UNAVAILABLE,
        headers={"Retry-After": LEASE_HEADROOM_RETRY_AFTER},
    )


def _log_lease_under_floor(
    workspace: Any, read: LeaseUnderFloor, *, reservation: int, estimate: int, key_id: str,
    request_id: str | None,
) -> None:
    """The mark of an insufficient_credits 402 that live leases would have
    made the lease-headroom 503, answered 402 because the workspace's
    headroom, counting what its leases hold, is under the fast path nodes'
    floor (fastpath_lease_headroom_503_floor_micro). There no lease is
    topped up, what the leases hold comes back only when they close, and the
    workspace can spend the rest first, so a retry cannot help and the
    truthful answer is that credit is needed.

    The response and its billing.insufficient_credits line are the 402's
    own, unchanged; this line, written before it with the same request_id,
    is the only difference, so an operator can count these and read the
    amounts the decision stood on: the headroom outside leases
    (available_microdollars, signed), what the leases hold
    (lease_held_microdollars) and the floor, beside the request's hold
    (reserved_microdollars) and estimate. It carries no model and no
    content."""
    logger.info(
        "billing.lease_under_floor_402 workspace_id=%s key_id=%s request_id=%s "
        "reserved_microdollars=%d estimated_microdollars=%d available_microdollars=%d "
        "lease_held_microdollars=%d floor_microdollars=%d",
        _log_value(workspace.id), _log_value(key_id), _log_value(request_id), reservation, estimate,
        read.available, read.lease_held, read.floor,
    )


def _authorize_contention_error() -> Exception:
    """503 with Retry-After for an authorize whose escrow committed but whose
    hold transaction exhausted its conflict retries on the workspace's hot
    row: its own concurrent requests won. The raise site refunds the escrow
    and logs billing.authorize_conflict_after_escrow, and the enclave retries,
    so it is an ExpectedHTTPException that Sentry's before_send drops; the
    response is the same as api_error's."""
    return expected_api_error(
        503,
        "Authorization contention; retry shortly.",
        ErrorType.SERVICE_UNAVAILABLE,
        headers={"Retry-After": "1"},
    )


def _log_credit_rebalance_busy(
    workspace_id: str, *, request_id: str | None, trace_id: str = "-",
) -> None:
    """The mark of the rebalance-busy 503: the workspace's credit covers the
    hold but is spread across shards, and the per-process rebalance cooldown
    is held by its other requests (storage_errors.CreditRebalanceBusy,
    raised by the typed authorize's credit recovery). The backend is healthy
    and the caller is asked to retry.

    The answer itself is the app's storage 503, unchanged, and the request
    log records only status and URL, so this line is what tells it from a
    storage outage: the billing 5xx deploy gate pairs it with the request
    log by trace_id, and the log-based counter
    trustedrouter_gateway_rebalance_busy_503 counts it for the authorize-503
    alert and for the rate alert (scripts/deploy/gateway_reliability.sh).
    Its prefix, "INFO <logger> billing.credit_rebalance_busy ", and
    "trace=<id>" are read by both, so a change to either is a change to
    them. It carries no key, amount or model."""
    logger.info(
        "billing.credit_rebalance_busy workspace_id=%s request_id=%s trace=%s",
        _log_value(workspace_id), _log_value(request_id), _log_value(trace_id),
    )


def _log_credit_headroom_raced(
    workspace_id: str, *, request_id: str | None, trace_id: str = "-",
) -> None:
    """The mark of the headroom-raced 503: the workspace's credit is spread
    across shards, and its own concurrent requests took the headroom from
    every bounded repair of the typed authorize's credit recovery
    (storage_errors.CreditHeadroomRaced, "credit headroom changed
    concurrently"). Aggregate exhaustion was not proven, nothing is held,
    and the caller is asked to retry.

    The answer itself is the app's storage 503, unchanged, and the request
    log records only status and URL, so this line is what tells it from a
    storage outage: the billing 5xx deploy gate pairs it with the request
    log by trace_id, and the log-based counter
    trustedrouter_gateway_headroom_raced_503 counts it for the authorize-503
    alert and for the rate alert (scripts/deploy/gateway_reliability.sh).
    Its prefix, "INFO <logger> billing.credit_headroom_raced ", and
    "trace=<id>" are read by both, so a change to either is a change to
    them. It carries no key, amount or model."""
    logger.info(
        "billing.credit_headroom_raced workspace_id=%s request_id=%s trace=%s",
        _log_value(workspace_id), _log_value(request_id), _log_value(trace_id),
    )


def _log_strict_budget_busy(
    workspace_id: str, *, request_id: str | None, trace_id: str = "-",
) -> None:
    """The mark of the strict-budget-busy 503: a key with a strict budget
    could not get its per-process admission slot (strict_budget.py: one
    strict authorize per key and 16 strict keys per process at once). This
    one waited STRICT_ADMISSION_WAIT_SECONDS for the slot, or found the
    key's or the process's waiters full (strict_budget.StrictBudgetBusy).
    Nothing is held, and the caller is asked to retry. On the Postgres
    store (AWS and Azure) the same exception also ends a strict reserve
    whose five-second budget ran out across serialization retries
    (storage_postgres.py), which is database slowness rather than a busy
    slot; the GCP counters this line feeds never see that store.

    The answer is the app's strict-busy 503 (main.py, Retry-After: 1), and
    the request log records only status and URL, so this line is what tells
    it from a storage outage: the billing 5xx deploy gate pairs it with the
    request log by trace_id, and the log-based counter
    trustedrouter_gateway_strict_budget_busy_503 counts it for the
    authorize-503 alert and for the rate alert
    (scripts/deploy/gateway_reliability.sh). Its prefix,
    "INFO <logger> billing.strict_budget_busy ", and "trace=<id>" are read
    by both, so a change to either is a change to them. The handler's own
    WARNING line for the 503 shares the event name but not the prefix, so
    neither reads it. It carries no key, amount or model."""
    logger.info(
        "billing.strict_budget_busy workspace_id=%s request_id=%s trace=%s",
        _log_value(workspace_id), _log_value(request_id), _log_value(trace_id),
    )


def _insufficient_credits_error(
    workspace: Any, *, reservation: int, estimate: int, body: GatewayAuthorizeRequest,
    input_tokens: int, key_id: str, request_id: str | None,
    credit_read: CreditRefusalRead | None = None,
) -> Exception:
    """402, but say WHICH plane the money is on when that is the real answer.

    A federated workspace is a SHADOW of one on the home plane, and credits
    never federate — they seed at zero here and only an explicit transfer moves
    them (trusted_router.credit_transfer). So a bare "Insufficient credits"
    would be actively misleading: it tells a customer who has a healthy balance
    on the home plane to go top up, and it tells an operator nothing about the
    actual fix, which is to run a transfer.

    Deliberately NOT auto-transferring on demand. Three reasons, any one of
    which is disqualifying:

      * A leaked key would become a drain on the whole workspace balance, not
        just this plane's. Auto-transfer turns "spend up to the key's limit
        here" into "pull the home balance across a jurisdiction boundary and
        then spend it", and it re-arms itself on every subsequent request.
      * It reintroduces the coupling federation exists to remove: the first
        request on a cold key would block on a synchronous home-plane call
        that MOVES MONEY. If the home plane goes away mid-transfer, an
        inference request is holding an escrow it has no durable place to
        resolve.
      * Moving funds across planes is an audited action, not a cache fill.

    The message stays true whether the customer never transferred or
    transferred and then spent it, because both have the same fix.

    `credit_read`, the typed store's read of the credit rows the refusal
    stands on, rides on the insufficient_credits 402 as
    X-TR-Credit-Refusal-Read for the fast-path edge's decide shadow
    (credit_refusal_read.py); the enclave keeps only an error's status,
    body and Retry-After, so it never reaches a customer.
    """
    # Do not read balances again here: a later snapshot would race other holds
    # and add database work to every denial. Log only known, content-free facts.
    logger.info(
        "billing.insufficient_credits workspace_id=%s key_id=%s request_id=%s "
        "model=%s reserved_microdollars=%d estimated_microdollars=%d estimated_input_tokens=%d "
        "output_token_budget=%d",
        _log_value(workspace.id), _log_value(key_id), _log_value(request_id),
        _log_value(body.model), reservation, estimate, input_tokens, body.output_estimate,
    )
    if getattr(workspace, "federated_home", ""):
        return api_error(
            402,
            "No spendable credits on this plane. This workspace is federated: "
            "credits do not federate with identity and must be transferred to "
            "this plane explicitly. A balance on the home plane is not "
            "spendable here.",
            ErrorType.CREDITS_NOT_ON_THIS_PLANE,
        )
    return api_error(
        402,
        f"Insufficient credits for this request's upfront reservation of {format_money_precise(reservation)}. "
        "The reservation covers the estimated input, output-token limit, and any additional usage costs; "
        "it is not the final charge. Reduce the output-token limit (max_tokens, max_completion_tokens, "
        "or max_output_tokens) or request size, wait for in-flight requests to finish, or add credits.",
        ErrorType.INSUFFICIENT_CREDITS,
        headers=credit_refusal_read_headers(credit_read) or None,
    )


def _api_key_for_gateway_lookup(
    *,
    api_key_hash: str | None,
    api_key_lookup_hash: str | None,
) -> Any | None:
    """Resolve the caller's key, federating from the home plane on a miss.

    Hooked HERE and not inside the store on purpose. This function is the
    exclusive resolver for the four enclave endpoints (validate, key,
    resolve-custom-model, authorize). Hooking STORE.get_key_by_lookup_hash
    instead would also silently federate the direct-to-control-plane
    raw-bearer path, which verifies secret_hash — material a federated
    record deliberately does not carry. Same lookup, different trust
    decision; they must not share a code path.

    A LOCALLY ISSUED key is authoritative and returned as-is. A FEDERATED
    one is a cached copy of somebody else's record and is age-checked
    first — see `_federated_key_still_valid`.
    """
    api_key = None
    if api_key_hash:
        api_key = STORE.get_key_by_hash(api_key_hash)
        if api_key is not None and api_key.hash != api_key_hash:
            raise api_error(401, "Invalid API key", ErrorType.INVALID_API_KEY)
    if api_key is None and api_key_lookup_hash:
        api_key = STORE.get_key_by_lookup_hash(api_key_lookup_hash)
    if api_key is not None and api_key_lookup_hash and api_key.lookup_hash != api_key_lookup_hash:
        raise api_error(401, "Invalid API key", ErrorType.INVALID_API_KEY)
    if api_key is not None and not getattr(api_key, "federated_home", ""):
        return api_key
    lookup = api_key_lookup_hash or getattr(api_key, "lookup_hash", None)
    if not lookup:
        return None
    resolved = _federated_key_still_valid(api_key, lookup)
    if resolved is not None and api_key_hash and resolved.hash != api_key_hash:
        raise api_error(401, "Invalid API key", ErrorType.INVALID_API_KEY)
    return resolved


def _assert_gateway_key_scope(api_key: Any) -> None:
    """Require `inference` for every kind of model-execution spend.

    This includes text, media, batch, and hosted-tool route types; the scope
    bounds the kind of authority rather than the model modality. See
    docs/design/oauth-scopes-and-app-economy.md, "Scopes: small, real,
    enforced".
    """
    scopes = frozenset(api_key.scopes)
    if batch_only(api_key) or (scopes and SCOPE_INFERENCE not in scopes):
        raise api_error(
            403,
            f"API key is missing required scope: {SCOPE_INFERENCE}",
            ErrorType.INSUFFICIENT_SCOPE,
        )


def _oauth_app_terms_for_key(api_key: Any) -> tuple[int, str]:
    if not api_key.app_id:
        return 0, ""

    suspended, markup_basis_points, owner_user_id = _oauth_app_provenance(api_key)
    if suspended:
        # Do not report INVALID_API_KEY: enclaves negative-cache that result,
        # so un-suspending the app would not promptly restore its valid key.
        raise api_error(
            403,
            "OAuth app is missing or suspended; new authorizations are forbidden",
            ErrorType.FORBIDDEN,
        )
    return markup_basis_points, owner_user_id


def _oauth_app_provenance(api_key: Any) -> tuple[bool, int, str]:
    if getattr(api_key, "federated_home", ""):
        # Case 1: all federated app terms come from home. A peer-local app with
        # the same slug is unrelated for both restrictions and billing.
        suspended = bool(getattr(api_key, "federated_app_suspended", False))
        markup_basis_points = int(getattr(api_key, "federated_app_markup_basis_points", 0))
        owner_user_id = str(getattr(api_key, "federated_app_owner_user_id", ""))
    else:
        app = STORE.get_oauth_app(api_key.app_id)
        if app is None:
            # Case 3: an orphaned home-plane app key fails closed.
            suspended = True
            markup_basis_points = 0
            owner_user_id = ""
        else:
            # Case 2: a home-plane key uses its authoritative local app row.
            owner = (
                STORE.get_user(app.owner_user_id)
                if app.markup_basis_points > 0
                else None
            )
            suspended = oauth_app_is_effectively_suspended(app, owner)
            markup_basis_points = int(app.markup_basis_points)
            owner_user_id = str(app.owner_user_id)

    return suspended, markup_basis_points, owner_user_id


def _oauth_app_is_suspended_for_key(api_key: Any) -> bool:
    """Resolve app suspension from the key's authoritative provenance."""
    return _oauth_app_provenance(api_key)[0]


def _federated_key_still_valid(cached: Any | None, lookup_hash: str) -> Any | None:
    """Serve a federated key only while it is young enough to trust.

    This is the ENTIRE revocation mechanism for a peer plane. Nothing pushes a
    revocation across: `upsert_federated_api_key` runs on a cache MISS, so
    without an age check a key the customer deleted at home keeps authorizing
    here forever, spending whatever credits were transferred to this plane, and
    the only remedy is a manual per-region row delete. The same applies to the
    `workspace_billing_paused` bit the shadow workspace carries — a pause that
    never arrives cannot quiesce anything.

    Three bands, and the middle one is the whole reason this is not just "call
    home every time":

      * Younger than the SOFT TTL: served from the local database. No
        cross-plane call, which is the availability property being bought.
      * Between the soft and hard TTLs: re-resolved, but a home plane that
        cannot answer does NOT fail the request — the cached record still
        serves. An outage at home must not become an outage here.
      * Past the HARD TTL: refused unless home answers. At some age
        "probably still valid" stops being good enough for a credential.

    A home plane that answers "no such key" REVOKES immediately in every band:
    that is a verdict, not an outage. The negative cache in
    services/federation.py bounds how often a revoked key can ask.
    """
    if cached is not None and batch_only(cached):
        raise api_error(403, "API key is unavailable", ErrorType.FORBIDDEN)
    settings = get_settings()
    home = getattr(settings, "federation_home_base_url", "") or ""
    token = getattr(settings, "federation_home_token", "") or ""
    if not home or not token:
        if cached is None:
            return None
        raise api_error(
            503, "Key directory is temporarily unavailable; retry shortly",
            ErrorType.SERVICE_UNAVAILABLE, headers={"Retry-After": "5"},
        )

    age = _federated_record_age_seconds(cached)
    if cached is not None and age < federation.SOFT_TTL_SECONDS:
        return cached

    client = _federation_client(home, token)
    try:
        record = client.resolve(lookup_hash)
    except FederationUnavailable as exc:
        if cached is not None and age < federation.HARD_TTL_SECONDS:
            logger.warning(
                "serving a stale federated key (age %ds): home plane unavailable",
                int(age),
            )
            return cached
        logger.warning(
            "federation.key_directory_unavailable home_host=%s cached_age_s=%s error_class=%s",
            _log_home_host(home),
            # An unstampable cached record reads as infinitely old; int(inf)
            # would raise OverflowError and turn the 503 into a 500.
            None if cached is None or age == float("inf") else int(age),
            type(exc).__name__,
        )
        raise api_error(
            503,
            "Key directory is temporarily unavailable; retry shortly",
            ErrorType.SERVICE_UNAVAILABLE,
            headers={"Retry-After": "5"},
        ) from exc
    if record is None:
        # Home genuinely does not know it: never issued, or REVOKED. Either
        # way this plane must stop serving it, cached copy or not.
        return None
    if (record.get("lookup_hash") != lookup_hash
            or type(record.get("key_hash")) is not str or not record["key_hash"]
            or type(record.get("workspace_id")) is not str or not record["workspace_id"]):
        raise api_error(401, "Invalid API key", ErrorType.INVALID_API_KEY)
    if record.get("batch_restriction") is not None or BATCH_SCOPE in (record.get("scopes") or ()):
        raise api_error(403, "API key is unavailable", ErrorType.FORBIDDEN)
    refreshed = STORE.upsert_federated_api_key(record)
    if (refreshed.lookup_hash != lookup_hash or refreshed.hash != record.get("key_hash")
            or refreshed.workspace_id != record.get("workspace_id") or batch_only(refreshed)):
        raise api_error(401, "Invalid API key", ErrorType.INVALID_API_KEY)
    return refreshed


def _federated_record_age_seconds(api_key: Any | None) -> float:
    """Seconds since this shadow was written, or "infinitely old".

    `created_at` is stamped by `federated_api_key_from_record` on every write,
    so for a federated record it means "when this plane last heard from home",
    and a successful refresh resets it.

    An unparseable or missing stamp counts as hard-expired rather than fresh.
    A record whose age cannot be established is exactly the one that must not
    be trusted indefinitely, and the failure is loud (a refresh, or a 503)
    instead of silent.
    """
    if api_key is None:
        return float("inf")
    raw = str(getattr(api_key, "created_at", "") or "")
    if not raw:
        return float("inf")
    try:
        stamped = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    if stamped.tzinfo is None:
        stamped = stamped.replace(tzinfo=dt.UTC)
    age = (dt.datetime.now(dt.UTC) - stamped).total_seconds()
    return float("inf") if age < -60 else max(0.0, age)


@lru_cache(maxsize=4)
def _federation_client(home: str, token: str) -> FederationClient:
    """One client per (home, token) so the breaker and single-flight state
    are shared across requests rather than reset on every call."""
    return FederationClient(home_base_url=home, peer_token=token)


def _require_monitor_model_key(
    body: dict[str, Any],
    api_key_lookup_hash: str,
    settings: Settings,
) -> None:
    from trusted_router.internal_model_access import require_internal_model_key

    require_internal_model_key(body, api_key_lookup_hash, settings)


def _force_partner_credit_routes(body: dict[str, Any]) -> None:
    _force_credit_routes(body, error_message="Parasail Liberty does not support BYOK routes")


def _force_credit_routes(body: dict[str, Any], *, error_message: str) -> None:
    prefs = provider_route_preferences(body)
    if prefs.usage_type == UsageType.BYOK:
        raise api_error(
            400,
            error_message,
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    provider = body.get("provider")
    if isinstance(provider, dict):
        body["provider"] = {**provider, "usage": "credits"}
    else:
        body["provider"] = {"usage": "credits"}


def _is_web_search_restricted_model(model_id: str, fallback_models: Any = None) -> bool:
    if isinstance(fallback_models, list) and any(
        isinstance(candidate, str) and _is_web_search_restricted_model(candidate)
        for candidate in fallback_models
    ):
        return True
    model = model_id.strip().lower()
    if model.startswith("nyte/"):
        model = "trustedrouter/" + model.removeprefix("nyte/")
    return any(
        model == prefix or model.startswith((f"{prefix}-", f"{prefix}/", f"{prefix}:"))
        for prefix in (
            "trustedrouter/zdr",
            "trustedrouter/e2e",
            "trustedrouter/confidential",
            "trustedrouter/verified",
            "trustedrouter/trusted",
            "trustedrouter/eu",
            "trustedrouter/green",
        )
    )


def _is_web_search_restricted_provider(provider: Any) -> bool:
    if not isinstance(provider, dict):
        return False
    if str(provider.get("min_privacy") or "").strip().lower() == "trusted":
        return True
    return str(provider.get("data_collection") or "").strip().lower() == "deny" or (
        str(provider.get("jurisdiction") or "").strip().lower() == "eu"
    )


def _report_route_fallbacks(body: GatewaySettleRequest) -> None:
    """Log every recovered failover; never report it to Sentry.

    This runs only for a successful settlement, so another candidate served
    the request: routing worked as designed. Sentry used to get one warning
    issue per model/provider pair and those buried real faults. A request
    whose every candidate failed never settles successfully and keeps its
    own error reporting on the refund path.
    """
    try:
        failures = [f for f in (getattr(body, "route_failures", None) or []) if isinstance(f, str)][
            :8
        ]
        providers = sorted({f.split("|", 1)[0] for f in failures if f})
        model = body.selected_model or body.model or "unknown"
        failed_providers = ",".join(providers) or "unknown"
        # Do not put raw upstream errors in logs. These fixed routing fields
        # are the full volume signal for failover dashboards.
        logger.info("gateway.provider_failover", extra={
            "failover_model": model[:100],
            "failed_providers": failed_providers[:200],
            "fallbacks": getattr(body, "route_fallbacks", None),
            "served_by": body.selected_endpoint or body.endpoint,
        })
    except Exception:  # noqa: BLE001 - observability must never break settlement
        logger.warning("route fallback log failed", exc_info=True)


def _route_failure_is_funding(failure_class: str) -> bool:
    """A gateway route-failure class ("upstream_4xx;http=402;funding") says out of funds."""
    tokens = {token.strip() for token in failure_class.split(";")}
    return "funding" in tokens or "http=402" in tokens


def _only_prepaid_provider(endpoint_ids: set[str], provider: str) -> bool:
    for endpoint_id in endpoint_ids:
        endpoint = _endpoint_for_id_compat(endpoint_id)
        if endpoint is not None and not endpoint.is_byok and endpoint.provider != provider:
            return False
    return True


def _observe_provider_funding(
    authorization: Any,
    body: GatewaySettleRequest,
    selected_endpoint: ModelEndpoint,
    *,
    success: bool,
) -> None:
    """Feed provider funding failures on prepaid routes into the routing hold.

    A refund whose selected prepaid route failed for lack of funds, or a
    pre-output fallback away from one (route_failures), puts that provider's
    prepaid routes behind every other candidate; a served prepaid request on
    the provider takes them back. Only routes this authorization holds count.
    Process-local and best effort: it must never fail a settlement.
    """
    try:
        authorized = set(getattr(authorization, "candidate_endpoint_ids", None) or [])
        endpoint_id = getattr(authorization, "endpoint_id", None)
        if endpoint_id:
            authorized.add(endpoint_id)
        if not selected_endpoint.is_byok:
            if success:
                ROUTING_STATE.release_provider_funding(selected_endpoint.provider)
            elif is_provider_funding_failure(
                error_status=body.error_status, error_type=body.error_type,
            ) and _only_prepaid_provider(authorized, selected_endpoint.provider):
                # A gateway refund names the authorization's primary route,
                # not the candidate whose error it carries; it identifies the
                # dry provider only when no other prepaid provider was tried.
                ROUTING_STATE.hold_provider_funding(selected_endpoint.provider)
                logger.warning(
                    "gateway.provider_funding_hold provider=%s endpoint=%s",
                    _log_value(selected_endpoint.provider), _log_value(selected_endpoint.id),
                )
        for failure in (getattr(body, "route_failures", None) or [])[:8]:
            if not isinstance(failure, str):
                continue
            parts = failure.split("|", 2)
            if len(parts) != 3 or parts[1] not in authorized or not _route_failure_is_funding(parts[2]):
                continue
            endpoint = _endpoint_for_id_compat(parts[1])
            if endpoint is None or endpoint.is_byok:
                continue
            if success and endpoint.provider == selected_endpoint.provider and not selected_endpoint.is_byok:
                continue
            ROUTING_STATE.hold_provider_funding(endpoint.provider)
            logger.warning(
                "gateway.provider_funding_hold provider=%s endpoint=%s",
                _log_value(endpoint.provider), _log_value(endpoint.id),
            )
    except Exception:  # noqa: BLE001 - a routing hint must never break settlement
        logger.warning("provider funding observation failed", exc_info=True)


def _refund_benchmark_sample_safely(
    body: GatewaySettleRequest,
    authorization: GatewayAuthorization,
    *,
    model: Any,
    selected_endpoint: ModelEndpoint,
    input_tokens: int,
    selected_usage_type: UsageType,
) -> ProviderBenchmarkSample | None:
    """The provider-error benchmark a refund records, or None if it cannot be built."""
    try:
        return ProviderBenchmarkSample.from_provider_error(
            model=model,
            provider_name=PROVIDERS[selected_endpoint.provider].name,
            input_tokens=input_tokens,
            elapsed_seconds=float(body.elapsed_seconds or 0.001),
            streamed=body.streamed,
            usage_type=selected_usage_type,
            error_status=body.error_status or 502,
            error_type=body.error_type or "provider_error",
            region=authorization.region,
            provider=selected_endpoint.provider,
            workspace_id=authorization.workspace_id,
        )
    except Exception:
        logger.warning(
            "provider benchmark write failed after refund finalize authorization_id=%s",
            authorization.id,
            exc_info=True,
        )
        return None


def _record_refund_benchmark_safely(
    sample: ProviderBenchmarkSample, authorization_id: str,
) -> None:
    try:
        STORE.record_provider_benchmark(sample)
    except Exception:
        # Money is already committed. Observability cannot change the response
        # or stop later background tasks. Storage retains its RPC deadlines.
        logger.warning(
            "provider benchmark write failed after refund finalize authorization_id=%s",
            authorization_id,
            exc_info=True,
        )


def _v2_authorize_hook(settings: Settings, request: Any, body: Any, authorization: GatewayAuthorization,
                       additions: dict, candidates: Any, federated: bool, replay: bool) -> None:
    if not in_v2_cohort(settings.regional_async_settle_shadow_policy(), authorization.workspace_id,
                        settings.async_settle_enabled, settings.async_settle_shadow_workspace_ids):
        return None
    try:
        from trusted_router.services.async_settle_shadow_cohort_runtime import authorize_http
        backend = typed_billing_store(STORE)
        authorize_http(request, body, authorization, additions, [e for _, e in candidates],
            typed=backend is not None and getattr(backend, "request_record_write_mode", "legacy") == "typed",
            federated=federated, replay=replay)
    except Exception:  # noqa: S110 - committed authorization owns the response
        pass


def _terminal_once(hook: Any, callback: Any) -> Any:
    # The boundary includes acquisition/import/entry, and retains either money
    # outcome before any observation error can escape. A faulty hook cannot retry it.
    invoked = False
    result: Any = None
    failure: BaseException | None = None
    def once() -> Any:
        nonlocal invoked, result, failure
        if not invoked:
            invoked = True
            try:
                result = callback()
            except BaseException as error:
                failure = error
        if failure is not None:
            raise failure
        return result
    try:
        hook(once)
    except Exception:  # noqa: S110 - observation errors preserve the money outcome
        pass
    return once()


def _v2_settle_hook(settings: Settings, request: Any, body: Any, authorization: GatewayAuthorization,
                    callback: Any) -> Any:
    if not in_v2_cohort(settings.regional_async_settle_shadow_policy(), authorization.workspace_id,
                        settings.async_settle_enabled, settings.async_settle_shadow_workspace_ids):
        return callback()
    def invoke(once: Any) -> Any:
        from trusted_router.services.async_settle_shadow_cohort_runtime import terminal_http
        return terminal_http(request, body, authorization, "settle", once)
    return _terminal_once(invoke, callback)


def _v2_refund_hook(settings: Settings, request: Any, body: Any, authorization: GatewayAuthorization,
                    callback: Any, *, success: bool) -> Any:
    if not in_v2_cohort(settings.regional_async_settle_shadow_policy(), authorization.workspace_id,
                        settings.async_settle_enabled, settings.async_settle_shadow_workspace_ids):
        return callback()
    def invoke(once: Any) -> Any:
        from trusted_router.services.async_settle_shadow_cohort_runtime import terminal_http
        return terminal_http(request, body, authorization, "settle" if success else "refund", once)
    return _terminal_once(invoke, callback)


def _v2_capture_hook(settings: Settings, authorization: GatewayAuthorization, body: Any,
                    endpoint: Any, document: Any, *, replay: bool) -> None:
    if not in_v2_cohort(settings.regional_async_settle_shadow_policy(), authorization.workspace_id,
                        settings.async_settle_enabled, settings.async_settle_shadow_workspace_ids):
        return None
    try:
        from trusted_router.services.async_settle_shadow_cohort_runtime import capture_prices
        if replay:
            endpoint = _select_authorized_endpoint(authorization, body)
            document = billing_pricing_snapshot(authorization)
        capture_prices(authorization, endpoint, document, model_catalog.MODEL_ENDPOINTS,
                       prices_match_booking=not replay)
    except Exception:  # noqa: S110 - capture cannot affect money
        pass


@spanner_rpc_budget(_BILLING_PATH_SPANNER_BUDGET_SECONDS)
@timed_gateway_sync
def _settle_gateway_with_admission_sync(
    body: GatewaySettleRequest,
    *,
    settings: Settings,
    background_tasks: BackgroundTasks | None = None,
    _shadow_request: Request | None = None,
    _authorization: GatewayAuthorization | None = None,
    _boot_auth: tuple[Request, bytes] | None = None,
    _boot_auth_outcome: str | None = None,
) -> dict[str, Any]:
    with gateway_phase("key_lookup_ms", after="routing_ms"):
        authorization = _authorization or STORE.get_gateway_authorization(body.authorization_id)
    if authorization is None:
        raise api_error(404, "Gateway authorization not found", ErrorType.NOT_FOUND)
    boot_auth_outcome = _boot_auth_outcome or _terminal_boot_auth_outcome(
        _boot_auth, authorization, kind="settle"
    )
    if _shadow_request is not None and in_v2_cohort(settings.regional_async_settle_shadow_policy(),
            authorization.workspace_id, settings.async_settle_enabled, settings.async_settle_shadow_workspace_ids):
        return _terminal_once(
            lambda once: _v2_settle_hook(settings, _shadow_request, body, authorization, once),
            lambda: _settle_gateway_with_admission_sync(body, settings=settings,
                background_tasks=background_tasks, _authorization=authorization,
                _boot_auth_outcome=boot_auth_outcome))
    if settings.async_settle_shadow_workspace_ids and authorization.workspace_id in settings.async_settle_shadow_workspace_ids:
        try:
            from trusted_router.services.async_settle_shadow import capture_authorization
            capture_authorization(authorization)
        except Exception:  # noqa: S110 - diagnostic failure cannot affect billing
            pass
    subject = authorization.key_hash
    if not _SETTLE_ADMISSION.try_acquire(
        subject,
        limit=settings.settle_per_key_inflight_limit,
    ):
        shape_counts.older_settle_not_admitted()
        logger.warning(
            "billing.settle_admission_limited",
            extra={
                "key_subject_fingerprint": hashlib.sha256(subject.encode("utf-8")).hexdigest()[:16],
                "limit": settings.settle_per_key_inflight_limit,
            },
        )
        raise api_error(
            503,
            "Settlement is temporarily unavailable; retry shortly.",
            ErrorType.SERVICE_UNAVAILABLE,
            headers={"Retry-After": "1"},
        )
    try:
        return _settle_gateway_authorization(
            body,
            success=True,
            settings=settings,
            background_tasks=background_tasks,
            _authorization=authorization,
            _boot_auth_outcome=boot_auth_outcome,
        )
    finally:
        _SETTLE_ADMISSION.release(subject)


@spanner_rpc_budget(_BILLING_PATH_SPANNER_BUDGET_SECONDS)
def _settle_gateway_authorization(
    body: GatewaySettleRequest,
    *,
    success: bool,
    settings: Settings,
    background_tasks: BackgroundTasks | None = None,
    _authorization: GatewayAuthorization | None = None,
    _shadow_request: Request | None = None,
    _boot_auth: tuple[Request, bytes] | None = None,
    _boot_auth_outcome: str | None = None,
) -> dict[str, Any]:
    timing_start = perf_counter()
    # getattr: some callers/tests build the settle body via model_construct,
    # which skips defaults for unset fields.
    if success and getattr(body, "route_fallbacks", None):
        _report_route_fallbacks(body)
    with gateway_phase("key_lookup_ms", after="routing_ms"):
        authorization = _authorization or STORE.get_gateway_authorization(body.authorization_id)
    if authorization is None:
        raise api_error(404, "Gateway authorization not found", ErrorType.NOT_FOUND)
    boot_auth_outcome = _boot_auth_outcome or _terminal_boot_auth_outcome(
        _boot_auth, authorization, kind="settle" if success else "refund"
    )
    if _shadow_request is not None and in_v2_cohort(settings.regional_async_settle_shadow_policy(),
            authorization.workspace_id, settings.async_settle_enabled, settings.async_settle_shadow_workspace_ids):
        return _terminal_once(
            lambda once: _v2_refund_hook(settings, _shadow_request, body, authorization, once, success=success),
            lambda: _settle_gateway_authorization(body, success=success, settings=settings,
                background_tasks=background_tasks, _authorization=authorization,
                _boot_auth_outcome=boot_auth_outcome))
    if settings.async_settle_shadow_workspace_ids and authorization.workspace_id in settings.async_settle_shadow_workspace_ids:
        try:
            from trusted_router.services.async_settle_shadow import capture_authorization
            capture_authorization(authorization)
        except Exception:  # noqa: S110 - diagnostic failure cannot affect billing
            pass
    shape_counts.older_settle(body, authorization, success=success)
    zero_reap_pending = (
        authorization.settled
        and success
        and authorization.zero_reap_at is not None
        and authorization.finalized_generation_id is None
    )
    if authorization.settled and not zero_reap_pending:
        return _settled_replay_response(authorization, body=body, settings=settings)

    if authorization.settlement in _RETIRED_SETTLEMENTS:
        logger.error(
            "billing.settle_retired_settlement authorization_id=%s settlement=%s",
            authorization.id,
            authorization.settlement,
        )
        raise api_error(
            409,
            "Authorization belongs to a retired settlement kind",
            ErrorType.CONFLICT,
        )
    # Detached request-local inputs only. Finalize builds its own mutable copy;
    # reservation and authorization claims still read/guard state inside T3.
    # Heartbeat fields are merged from the live row by the settled UPDATE.
    authorization_snapshot = (
        copy.deepcopy(authorization) if authorization.settlement == "local" else None
    )

    if body.tags is not None:
        try:
            if not tags_match(body.tags, authorization.tags):
                logger.warning(
                    "gateway settlement tags ignored authorization_id=%s "
                    "authorized_tag_count=%d supplied_tag_count=%d",
                    authorization.id,
                    len(authorization.tags),
                    len(body.tags),
                )
        except InvalidTags as exc:
            logger.warning(
                "invalid gateway settlement tags ignored authorization_id=%s "
                "authorized_tag_count=%d error=%s",
                authorization.id,
                len(authorization.tags),
                str(exc),
            )

    settle_body = _settle_body_with_safe_attribution(body, authorization.id)
    settle_body = _settle_body_with_safe_client_context(settle_body, authorization.id)
    if _authorization_is_synthetic(authorization):
        metadata = settle_body.get("metadata")
        synthetic_metadata = dict(metadata) if isinstance(metadata, dict) else {}
        synthetic_metadata["trustedrouter_synthetic"] = "true"
        settle_body["metadata"] = synthetic_metadata
        settle_body["app"] = SYNTHETIC_APP_NAME
    if not success:
        client_context = settle_body.get("client")
        client_fields = client_context if isinstance(client_context, dict) else {}
        logger.info(
            "gateway.refund_client_context authorization_id=%s gateway_request_id=%s "
            "sdk=%s sdk_version=%s attempt=%s prev_outcome=%s prev_error_class=%s "
            "prev_host=%s failover_used=%s",
            authorization.id,
            settle_body.get("gateway_request_id"),
            client_fields.get("sdk"),
            client_fields.get("sdk_version"),
            client_fields.get("attempt"),
            client_fields.get("prev_outcome"),
            client_fields.get("prev_error_class"),
            client_fields.get("prev_host"),
            client_fields.get("failover_used"),
        )
    # This field is control-plane-owned. Never trust a caller-supplied value;
    # only the selected endpoint and frozen price history may set operator COGS.
    settle_body.pop(PARTNER_OPERATOR_COST_SETTLE_FIELD, None)
    settle_body.pop(USER_MODEL_PAYOUT_SETTLE_FIELD, None)
    settle_body.pop(USER_MODEL_OWNER_SETTLE_FIELD, None)
    settle_body.pop(USER_MODEL_ID_SETTLE_FIELD, None)
    settle_body.pop(CUSTOM_MODEL_MARKUP_PAYOUT_SETTLE_FIELD, None)
    settle_body.pop(CUSTOM_MODEL_MARKUP_CHARGE_SETTLE_FIELD, None)
    settle_body.pop(CUSTOM_MODEL_MARKUP_OWNER_SETTLE_FIELD, None)
    settle_body.pop(CUSTOM_MODEL_MARKUP_ID_SETTLE_FIELD, None)
    settle_body.pop(APP_MARKUP_PAYOUT_SETTLE_FIELD, None)
    settle_body.pop(APP_MARKUP_OWNER_SETTLE_FIELD, None)
    settle_body.pop(APP_MARKUP_APP_ID_SETTLE_FIELD, None)
    from trusted_router.services.settle_outbox_apply import PROVIDER_NAME_SETTLE_FIELD

    settle_body.pop(PROVIDER_NAME_SETTLE_FIELD, None)

    user_model_pair = _authorized_user_model_pair(authorization)
    # A marked row's settle is priced from the row alone, and tells the lease's
    # answer (services/fastpath_marked.py).
    marked_row = success and authorization.lease_mark is not None
    marked_endpoint_id = _marked_endpoint_id(authorization, body) if marked_row else None
    if marked_row:
        selected_endpoint = (
            _marked_settlement_endpoint(authorization, marked_endpoint_id) if marked_endpoint_id is not None else None
        )
    else:
        selected_endpoint = _select_authorized_endpoint(authorization, body)
    # One that the catalog does not list takes no new requests, held or not.
    held_route = marked_row and selected_endpoint is not None and endpoint_for_id(selected_endpoint.id) is None
    if selected_endpoint is None:
        missing_here = (
            marked_endpoint_id if marked_row else _authorized_endpoint_missing_here(authorization, body)
        )
        if not marked_row:
            selected_endpoint = _held_settlement_endpoint(authorization, body, missing_here, success=success)
        held_route = selected_endpoint is not None
        if selected_endpoint is None and missing_here is not None:
            # Authorized, but this revision's catalog does not list the
            # endpoint: during a rollout the authorize ran on a revision
            # whose hourly manifest admitted a route this older one still
            # leaves out. A 400 here is a terminal refusal (the gateway's
            # outbox files it as dead and the charge is lost); a 503 is
            # retried, and the retry reaches a revision that can price it.
            # The snapshot settle's designed 503 writes the line the
            # "settle 503 not marked retryable" policy pairs with each settle
            # or refund 503, and is not a Sentry error event.
            from trusted_router.services.async_settle_handler import unavailable

            logger.warning(
                "billing.settle_endpoint_not_in_this_catalog authorization_id=%s "
                "endpoint_id=%s kind=%s",
                _log_value(authorization.id),
                _log_value(missing_here),
                "settle" if success else "refund",
            )
            raise unavailable(SETTLE_ENDPOINT_NOT_IN_THIS_CATALOG)
    if selected_endpoint is None:
        logger.warning(
            "billing.settle_endpoint_not_authorized authorization_id=%s endpoint_id=%s kind=%s",
            _log_value(authorization.id),
            _log_value(body.selected_endpoint_id or "-"),
            "settle" if success else "refund",
        )
        raise api_error(
            400,
            "selected endpoint was not authorized for this gateway request",
            ErrorType.BAD_REQUEST,
        )
    # A held route takes no new requests, and the other routes this request tried
    # may be held too, so its outcome cannot say which provider lacks funds.
    if not zero_reap_pending and not held_route:
        _observe_provider_funding(authorization, body, selected_endpoint, success=success)
    if (
        selected_endpoint.model_id == POLYPHEMUS_MODEL_ID
        and body.input_count == 0
        and body.output_count == 0
    ):
        # Pre-token-meter enclaves settle 0/0 usage with a fixed one-microdollar
        # fee. Preserve their tariff through rolling deploys and durable retries.
        # Keep the same authorization/idempotency key; never re-run selection.
        selected_endpoint = replace(
            selected_endpoint,
            prompt_price_microdollars_per_million_tokens=0,
            published_prompt_price_microdollars_per_million_tokens=0,
            request_price_microdollars=LEGACY_SELECTOR_FEE_MICRODOLLARS,
            price_tiers=(),
            published_price_tiers=(),
        )
    model = (
        user_model_pair[0]
        if user_model_pair is not None
        else _model_for_authorized_endpoint(selected_endpoint)
    )
    if model is None and marked_row:
        # Only its id is used, and the row has that.
        model = Model(
            id=selected_endpoint.model_id, name=selected_endpoint.model_id,
            provider=selected_endpoint.provider, context_length=0,
        )
    if model is None:
        raise api_error(500, "Authorized model is no longer configured", ErrorType.INTERNAL_ERROR)
    auth_ms = (perf_counter() - timing_start) * 1000

    output_tokens = body.output_count
    service_tier = (
        None if user_model_pair is not None else _actual_service_tier_or_error(body.service_tier)
    )
    if (
        success
        and service_tier == "priority"
        and selected_endpoint.provider == "openai"
        and selected_endpoint.id not in _authorized_endpoint_ids(authorization)
    ):
        # The authorized endpoint is missing from this catalog, so the model default was chosen.
        # Priority on an unlisted route can exceed the hold; retry on a revision that lists it.
        from trusted_router.services.async_settle_handler import unavailable

        logger.warning(
            "billing.settle_endpoint_not_in_this_catalog authorization_id=%s "
            "endpoint_id=%s kind=%s",
            _log_value(authorization.id),
            _log_value(
                _authorized_endpoint_missing_here(authorization, body) or selected_endpoint.id
            ),
            "settle",
        )
        raise unavailable(SETTLE_ENDPOINT_NOT_IN_THIS_CATALOG)
    # Owner endpoints speak the OpenAI chat dialect, whose prompt_tokens
    # already INCLUDES any cached subset — the "trustedrouter" branch of
    # normalized_prompt_accounting (also what the outbox repair path uses).
    # Adding cache counts on top would double-bill the prompt and let an owner
    # who reports cached_tokens == prompt_tokens double their revenue. Owner
    # prices have no cache tier, so the whole prompt bills at the prompt price.
    # Fixed-fee and media routes validate the submitted usage, not the
    # normalized token partitions (which can legitimately clamp to zero).
    reported_cache = bool(
        body.cache_read_count or body.cache_creation_count or body.cache_creation_1h_input_tokens
    )
    uncached_input, total_input, cache_read, cache_creation = normalized_prompt_accounting(
        selected_endpoint.provider, body, model_id=selected_endpoint.model_id
    )
    if (cache_read, cache_creation) != (body.cache_read_count, body.cache_creation_count):
        logger.warning("gateway.settle cache counters clamped to inclusive input total")
        body = body.model_copy(update={
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_creation,
        })
        # Activity and outbox replay use the sanitized dict captured before pricing.
        settle_body["cache_read_input_tokens"] = cache_read
        settle_body["cache_creation_input_tokens"] = cache_creation
        settle_body.pop("cached_input_tokens", None)
        settle_body.pop("cached_tokens", None)
    cache_creation_1h = body.cache_creation_1h_count
    if (body.cache_creation_1h_input_tokens or 0) > cache_creation:
        settle_body["cache_creation_1h_input_tokens"] = cache_creation
        logger.warning("gateway.settle cache_creation_1h_input_tokens clamped to cache creation total")
    if user_model_pair is not None:
        uncached_input = total_input
    partner_mode = _partner_billing_mode_or_error(
        requested_model_id=authorization.requested_model_id,
        route_type=body.route_type,
        idempotency_key=authorization.idempotency_key,
    )
    if user_model_pair is not None and partner_mode is not None:
        raise api_error(
            400,
            "User-provided models do not support partner billing",
            ErrorType.BAD_REQUEST,
        )
    if partner_mode is not None and UsageType.for_endpoint(selected_endpoint) != UsageType.CREDITS:
        raise api_error(
            400,
            "Parasail Liberty does not support BYOK routes",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    # Only Fugu defines this provider-private tier basis. Ignoring the field
    # for every other model prevents a future provider extension from silently
    # selecting a cheaper context tier.
    price_tier_input_tokens = _provider_price_tier_input_tokens(
        selected_endpoint,
        body.price_tier_input_tokens,
    )
    video_cost = None
    if success and authorization.video_pricing_snapshot is not None:
        if body.route_type != "videos" or total_input or reported_cache:
            raise api_error(400, "Video settlement requires video output usage only", ErrorType.BAD_REQUEST)
        try:
            video_cost = video_cost_microdollars(
                authorization.video_pricing_snapshot, selected_endpoint.id,
                output_tokens=output_tokens,
                quoted_microdollars=body.additional_cost_microdollars,
            )
        except ValueError as exc:
            raise api_error(400, str(exc), ErrorType.BAD_REQUEST) from exc
    billing_snapshot = billing_pricing_snapshot(authorization)
    if not zero_reap_pending:
        try:
            _v2_capture_hook(settings, authorization, body, selected_endpoint, billing_snapshot, replay=False)
        except Exception:  # noqa: S110 - observation entry cannot become a money failure
            pass
        if settings.async_settle_shadow_workspace_ids and authorization.workspace_id in settings.async_settle_shadow_workspace_ids:
            try:
                from trusted_router.services.async_settle_shadow import capture_prices
                capture_prices(authorization, selected_endpoint, billing_snapshot, model_catalog.MODEL_ENDPOINTS)
            except Exception:  # noqa: S110 - diagnostic failure cannot affect billing
                pass
    priced_by_snapshot = billing_snapshot is not None and not (
        selected_endpoint.id in _authorized_endpoint_ids(authorization)
        and openai_priority_applies(selected_endpoint, service_tier, at=authorization.created_at)
    )
    actual_cost = (
        video_cost if video_cost is not None else custom_model_cost_microdollars(
            input_tokens=total_input,
            output_tokens=output_tokens,
            prompt_price=int(authorization.user_model_prompt_price_microdollars_per_m or 0),
            completion_price=int(authorization.user_model_completion_price_microdollars_per_m or 0),
        )
        if user_model_pair is not None
        else partner_cost_microdollars(
            partner_mode,
            input_tokens=total_input,
            output_tokens=output_tokens,
        )
        if partner_mode is not None
        else _endpoint_cost_microdollars_from_document(
            billing_snapshot,
            selected_endpoint.id,
            uncached_input,
            output_tokens,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
            cache_creation_1h_tokens=cache_creation_1h,
            price_tier_input_tokens=price_tier_input_tokens,
        )
        if priced_by_snapshot and billing_snapshot is not None
        else _endpoint_cost_microdollars(
            selected_endpoint,
            uncached_input,
            output_tokens,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
            cache_creation_1h_tokens=cache_creation_1h,
            price_tier_input_tokens=price_tier_input_tokens,
            effective_at=authorization.created_at,
            service_tier=service_tier,
        )
    )
    app_markup_micro = 0
    custom_model_markup_micro = 0
    if not success:
        # A refund books zero and releases the frozen hold. Never require a
        # route marker from a generic abort path; the authorization id is the
        # durable authority and refusing a refund can strand funds for 26h.
        actual_cost = 0
    elif user_model_pair is not None:
        # The token counts come from the PAYEE's own meter (the owner endpoint
        # reports usage; the enclave forwards it). Catalog providers are
        # trusted to overrun a hold by a little; an owner who reports
        # 10^7 tokens for a 10-token answer must not be able to drain the
        # caller and pocket 70%. The hold the caller authorized — estimated
        # prompt at frozen prices plus max_output — is the ceiling.
        if actual_cost > authorization.estimated_microdollars:
            logger.warning(
                "billing.user_model_settle_capped_to_hold",
                extra={
                    "authorization_id": authorization.id,
                    "user_provided_model_id": authorization.user_provided_model_id,
                    "reported_microdollars": actual_cost,
                    "hold_microdollars": authorization.estimated_microdollars,
                    "input_tokens": total_input,
                    "output_tokens": output_tokens,
                },
            )
            actual_cost = authorization.estimated_microdollars
    else:
        actual_cost = _native_batch_cost_or_error(
            actual_cost,
            route_type=body.route_type,
            provider=selected_endpoint.provider,
            idempotency_key=authorization.idempotency_key,
            native_batch_eligible=authorization.native_batch_eligible,
            selected_usage_type=UsageType.for_endpoint(selected_endpoint),
        )
    rampart_byok_reference: int | None = None
    if success and authorization.rampart_fee_basis_points:
        byok = UsageType.for_endpoint(selected_endpoint).is_byok()
        if byok:
            rampart_byok_reference = actual_cost
        actual_cost = rampart_charge_microdollars(
            actual_cost, byok=byok, receipt_total_bps=authorization.receipt_fee_basis_points,
            rampart_bps=authorization.rampart_fee_basis_points,
            passthrough=provider_model_uses_passthrough_retail_price(selected_endpoint.provider, selected_endpoint.model_id),
        )
    elif (
        success
        and authorization.receipt_fee_basis_points > 0
        and UsageType.for_endpoint(selected_endpoint) == UsageType.CREDITS
        and user_model_pair is None
        and partner_mode is None
    ):
        actual_cost = signed_receipt_price_microdollars(
            actual_cost, authorization.receipt_fee_basis_points
        )
    if success and authorization.custom_model_markup_basis_points > 0:
        custom_model_markup_micro = custom_model_markup_microdollars(
            actual_cost,
            authorization.custom_model_markup_basis_points,
        )
        actual_cost += custom_model_markup_micro
    additional_cost = body.additional_cost_microdollars
    if authorization.model_id == design_billing.MODEL:
        job = STORE.design_purchases().owned(design_jobs.public_id(authorization.id), authorization.workspace_id, authorization.key_hash)
        if (not job or job.authorization_id != authorization.id or body.route_type != design_billing.ROUTE
            or selected_endpoint.id != design_billing.ENDPOINT or additional_cost or reported_cache
            or body.service_tier or body.usage_estimated or job.status != ("settle_due" if success else "refund_due")
            or (total_input, output_tokens) != (job.prompt_tokens, job.completion_tokens)):
            raise api_error(409, "Design settlement requires a matching terminal receipt", ErrorType.CONFLICT)
        actual_cost = job.cost
    elif body.route_type == design_billing.ROUTE:
        raise api_error(400, "Authorization is not for a design purchase", ErrorType.BAD_REQUEST)
    fetch_operator_cost = (
        billing_snapshot.get("fetch_upstream_cost_microdollars")
        if authorization.model_id == FETCH_MODEL_ID and billing_snapshot is not None else None
    )
    if authorization.model_id == FETCH_MODEL_ID:
        if additional_cost or (success and (
            body.route_type != FETCH_ROUTE_TYPE or total_input or output_tokens
            or reported_cache or body.service_tier
            or billing_snapshot is None
            or type(fetch_operator_cost) is not int or fetch_operator_cost <= 0
            or actual_cost <= 0
            or actual_cost + app_markup_microdollars(
                actual_cost, authorization.app_markup_basis_points,
            ) != authorization.estimated_microdollars
        )):
            raise api_error(400, "Fetch settlement must match its frozen request fee", ErrorType.BAD_REQUEST)
    elif body.route_type == FETCH_ROUTE_TYPE:
        raise api_error(400, "Authorization is not for Fetch", ErrorType.BAD_REQUEST)
    if authorization.model_id in TRANSCRIPTION_MODELS:
        transcription_spec = TRANSCRIPTION_MODELS[authorization.model_id]
        if success and transcription_spec.token_billed:
            if (
                body.route_type != "audio.transcriptions" or additional_cost != 0
                or not 0 < total_input <= TRANSCRIPTION_MAX_INPUT_TOKENS
                or not 0 <= output_tokens <= TRANSCRIPTION_MAX_OUTPUT_TOKENS
                or reported_cache or body.service_tier
                or actual_cost > authorization.estimated_microdollars
            ):
                raise api_error(400, "Invalid transcription token settlement", ErrorType.BAD_REQUEST)
        elif success and (
            body.route_type != "audio.transcriptions"
            or total_input or output_tokens or reported_cache
            or body.service_tier
            or additional_cost != authorization.additional_cost_reservation_microdollars
            or additional_cost <= 0
        ):
            raise api_error(400, "Transcription settlement must match its frozen audio quote", ErrorType.BAD_REQUEST)
        if not success and additional_cost:
            raise api_error(400, "Transcription refunds cannot charge for audio", ErrorType.BAD_REQUEST)
        if not transcription_spec.token_billed:
            actual_cost = 0
    elif body.route_type == "audio.transcriptions":
        raise api_error(400, "Authorization is not for transcription", ErrorType.BAD_REQUEST)
    if authorization.model_id in SPEECH_MODELS:
        # A generic refund must still work, but a success may not omit the
        # character charge, smuggle token usage, or replay under another route.
        speech_spec = SPEECH_MODELS[authorization.model_id]
        if success and speech_spec.token_billed:
            if (body.route_type != "audio.speech" or additional_cost != 0
                or not 0 < total_input <= 8192 or not 0 < output_tokens <= 16384
                or reported_cache or body.service_tier
                or actual_cost > authorization.estimated_microdollars):
                raise api_error(400, "Invalid speech token settlement", ErrorType.BAD_REQUEST)
        elif success and (
            body.route_type != "audio.speech"
            or total_input != 0 or output_tokens != 0 or reported_cache
            or additional_cost != authorization.additional_cost_reservation_microdollars
            or additional_cost <= 0
        ):
            raise api_error(400, "Speech settlement must match its frozen character quote", ErrorType.BAD_REQUEST)
        if not success and additional_cost:
            raise api_error(400, "Speech refunds cannot charge for audio", ErrorType.BAD_REQUEST)
        if not speech_spec.token_billed:
            actual_cost = 0
    elif body.route_type == "audio.speech":
        raise api_error(400, "Authorization is not for speech", ErrorType.BAD_REQUEST)
    if (
        body.route_type == "videos"
        and authorization.video_pricing_snapshot is not None
        and success
    ):
        if actual_cost > authorization.estimated_microdollars:
            raise api_error(400, "Video token cost exceeds the authorized reservation", ErrorType.BAD_REQUEST)
    if user_model_pair is not None and additional_cost:
        raise api_error(
            400,
            "User-provided models do not support additional settlement cost",
            ErrorType.BAD_REQUEST,
        )
    if additional_cost:
        if body.route_type not in _ADDITIONAL_COST_ROUTE_TYPES:
            raise api_error(
                400,
                "additional cost settlement requires a supported hosted tool or media route",
                ErrorType.BAD_REQUEST,
            )
        if additional_cost > authorization.additional_cost_reservation_microdollars:
            raise api_error(
                400,
                "additional cost exceeds the authorized reservation",
                ErrorType.BAD_REQUEST,
            )
        if UsageType.for_endpoint(selected_endpoint) != UsageType.CREDITS:
            raise api_error(
                400,
                "additional cost settlement requires a Credits route",
                ErrorType.BAD_REQUEST,
            )
        actual_cost += additional_cost
    if success and authorization.app_markup_basis_points > 0:
        # THE HOLD AND THE CHARGE MUST MARK UP THE SAME BASE: authorize marks
        # model estimate plus hosted-tool/media reservation, so settle marks up
        # model cost plus the corresponding additional cost.
        proposed_app_markup_micro = app_markup_microdollars(
            actual_cost, authorization.app_markup_basis_points
        )
        actual_cost += proposed_app_markup_micro
    input_tokens = total_input
    selected_usage_type = UsageType.for_endpoint(selected_endpoint)
    if success and selected_endpoint.model_id == POLYPHEMUS_MODEL_ID:
        # The new selector meter can settle against an old one-microdollar
        # admission during a mixed rollout. Never exceed its frozen hold.
        actual_cost = min(actual_cost, authorization.estimated_microdollars)
    if not success:
        # Every ledger backend books zero on a refund; keep the response and
        # settle intent aligned after all pricing branches.
        actual_cost = 0
    if success and authorization.app_markup_basis_points > 0:
        # THE PAYOUT IS A FUNCTION OF THE FINAL CHARGE: authorization freezes
        # the rate, while every clamp/cap/adjustment above decides the base.
        app_markup_micro = app_markup_microdollars_from_charge(
            actual_cost, authorization.app_markup_basis_points
        )
    if success and authorization.custom_model_markup_basis_points > 0:
        # Caps can truncate the proposed charge. The payout is based only on
        # the prompt-wrapper markup that survived the final cap, after the
        # outer app markup and hosted costs are removed.
        collected_custom_markup = collected_custom_model_markup_microdollars(
            actual_cost,
            authorization.custom_model_markup_basis_points,
            app_markup_basis_points=authorization.app_markup_basis_points,
            additional_cost_microdollars=additional_cost,
        )
        custom_model_markup_micro = min(
            custom_model_markup_micro,
            collected_custom_markup,
        )
    operator_cost = (
        owner_share_microdollars(max(0, actual_cost - app_markup_micro))
        if user_model_pair is not None
        else _endpoint_cost_microdollars(
            selected_endpoint,
            uncached_input,
            output_tokens,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
            cache_creation_1h_tokens=cache_creation_1h,
            price_tier_input_tokens=price_tier_input_tokens,
            effective_at=authorization.created_at,
            service_tier=service_tier,
        )
        if partner_mode == PartnerBillingMode.INTERNAL
        else None
    )
    if authorization.model_id == FETCH_MODEL_ID:
        operator_cost = fetch_operator_cost if success else 0
    if (
        not zero_reap_pending
        and success
        and selected_usage_type == UsageType.CREDITS
        and actual_cost > authorization.estimated_microdollars
    ):
        logger.warning(
            "billing.settlement_exceeded_reservation",
            extra={
                "authorization_id": authorization.id,
                "workspace_id": authorization.workspace_id,
                "model": model.id,
                "provider": selected_endpoint.provider,
                "estimated_microdollars": authorization.estimated_microdollars,
                "actual_microdollars": actual_cost,
                "overrun_microdollars": actual_cost - authorization.estimated_microdollars,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        )
    generation_model_id = (
        PARASAIL_LIBERTY_2_0_MODEL_ID if partner_mode == PartnerBillingMode.TOP_LEVEL else model.id
    )
    generation_provider = (
        "parasail" if partner_mode == PartnerBillingMode.TOP_LEVEL else selected_endpoint.provider
    )
    generation_provider_name = (
        generation_provider
        if marked_row and generation_provider not in PROVIDERS
        else PROVIDERS[generation_provider].name
    )

    generation_id: str | None = None
    generation: Generation | None = None
    # A marked row's is made of what an intent would say (fastpath_marked).
    if success and not marked_row:
        generation = Generation.from_settle_body(
            authorization=authorization,
            provider_name=generation_provider_name,
            model_id=generation_model_id,
            usage_type=selected_usage_type,
            provider=generation_provider,
            body=settle_body,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            actual_cost_microdollars=actual_cost,
            app_markup_microdollars=app_markup_micro,
            custom_model_markup_microdollars=custom_model_markup_micro,
            operator_cost_microdollars=operator_cost,
            rampart_byok_reference_microdollars=rampart_byok_reference,
        )
        generation_id = generation.id
    if zero_reap_pending and not marked_row:
        authorization = _record_zero_reap_settle_route(
            authorization,
            generation=generation,
            typed_store=typed_billing_store(STORE),
            mark_intent="settle",
            settings=settings,
        )
        return _settled_replay_response(authorization, body=body, settings=settings)

    user_model_payout: UserModelPayout | None = None
    if user_model_pair is not None:
        owner_user_id = str(authorization.user_model_owner_user_id or "")
        user_model_id = str(authorization.user_provided_model_id or "")
        user_model_payout = UserModelPayout(
            owner_user_id=owner_user_id,
            model_id=user_model_id,
            amount_microdollars=(
                owner_share_microdollars(max(0, actual_cost - app_markup_micro)) if success else 0
            ),
            payer_workspace_id=authorization.workspace_id,
        )

    app_markup_payout: AppMarkupPayout | None = None
    if authorization.app_markup_basis_points > 0:
        app_markup_payout_micro = (
            app_markup_owner_share_microdollars(app_markup_micro) if success else 0
        )
        if app_markup_payout_micro > app_markup_micro:
            logger.error(
                "billing.app_markup_payout_exceeded_collected_markup",
                extra={
                    "authorization_id": authorization.id,
                    "payout_microdollars": app_markup_payout_micro,
                    "markup_microdollars": app_markup_micro,
                },
            )
            app_markup_payout_micro = app_markup_micro
        app_markup_payout = AppMarkupPayout(
            owner_user_id=authorization.app_owner_user_id,
            app_id=authorization.app_id,
            amount_microdollars=app_markup_payout_micro,
            payer_workspace_id=authorization.workspace_id,
        )

    custom_model_markup_payout: CustomModelMarkupPayout | None = None
    if authorization.custom_model_markup_basis_points > 0:
        custom_model_markup_payout = CustomModelMarkupPayout(
            owner_user_id=authorization.custom_model_owner_user_id,
            model_id=str(authorization.custom_model_id or ""),
            amount_microdollars=(
                custom_model_markup_owner_share_microdollars(
                    custom_model_markup_micro
                )
                if success
                else 0
            ),
            payer_workspace_id=authorization.workspace_id,
        )

    # C1 removed the GCP legacy finalize branch; Spanner finalizes through typed
    # billing unconditionally. The memory store still uses the single-book path.
    _typed_store = typed_billing_store(STORE)
    is_typed = _typed_store is not None
    intent_kind = "settle" if success else "refund"
    is_customer_billing_event = partner_mode != PartnerBillingMode.INTERNAL
    enqueue_ms = 0.0
    outbox_enqueued = False
    refill_required = (
        settings.service_surface == "internal"
        and success
        and is_customer_billing_event
        and (selected_usage_type == UsageType.CREDITS or rampart_byok_reference is not None)
    )
    refill_attached = not refill_required
    # A refund's provider-error benchmark is pure computation; build it before
    # finalize so the one-commit settle can record it in its money commit.
    refund_benchmark = (
        None
        if success or _is_synthetic_settlement(body, authorization)
        else _refund_benchmark_sample_safely(
            body,
            authorization,
            model=model,
            selected_endpoint=selected_endpoint,
            input_tokens=input_tokens,
            selected_usage_type=selected_usage_type,
        )
    )
    durable_intent: SettleOutboxRow | None = None
    settle_intent: SettleOutboxRow | None = None
    if settings.settle_outbox_enabled:
        try:
            frozen_settle_body = _settle_repair_metadata(settle_body)
            if rampart_byok_reference is not None:
                frozen_settle_body["rampart_byok_reference_microdollars"] = rampart_byok_reference
            if operator_cost is not None:
                frozen_settle_body[PARTNER_OPERATOR_COST_SETTLE_FIELD] = operator_cost
            if user_model_payout is not None:
                frozen_settle_body[USER_MODEL_PAYOUT_SETTLE_FIELD] = (
                    user_model_payout.amount_microdollars
                )
                frozen_settle_body[USER_MODEL_OWNER_SETTLE_FIELD] = user_model_payout.owner_user_id
                frozen_settle_body[USER_MODEL_ID_SETTLE_FIELD] = user_model_payout.model_id
            if app_markup_payout is not None:
                frozen_settle_body[APP_MARKUP_PAYOUT_SETTLE_FIELD] = (
                    app_markup_payout.amount_microdollars
                )
                frozen_settle_body[APP_MARKUP_OWNER_SETTLE_FIELD] = app_markup_payout.owner_user_id
                frozen_settle_body[APP_MARKUP_APP_ID_SETTLE_FIELD] = app_markup_payout.app_id
            if custom_model_markup_payout is not None:
                frozen_settle_body[CUSTOM_MODEL_MARKUP_CHARGE_SETTLE_FIELD] = (
                    custom_model_markup_micro
                )
                frozen_settle_body[CUSTOM_MODEL_MARKUP_PAYOUT_SETTLE_FIELD] = (
                    custom_model_markup_payout.amount_microdollars
                )
                frozen_settle_body[CUSTOM_MODEL_MARKUP_OWNER_SETTLE_FIELD] = (
                    custom_model_markup_payout.owner_user_id
                )
                frozen_settle_body[CUSTOM_MODEL_MARKUP_ID_SETTLE_FIELD] = (
                    custom_model_markup_payout.model_id
                )
            if settings.fastpath_full_record and success:
                from trusted_router.services.settle_outbox_apply import (
                    settle_body_with_provider_name,
                )

                intent_body = settle_body_with_provider_name(
                    frozen_settle_body, authorization_id=authorization.id,
                    model_id=generation_model_id, selected_endpoint_id=selected_endpoint.id,
                )
            else:
                intent_body = json.dumps(frozen_settle_body, separators=(",", ":"))
            # §5.4 honest scope: durability starts only when this intent commits;
            # crashes before it still rely on enclave redelivery. MF4/MF5 freeze
            # the finalize path and exact resolved cost used by the inline attempt.
            settle_intent = SettleOutboxRow(
                authorization_id=authorization.id,
                intent_kind=intent_kind,
                settle_origin="typed" if is_typed else "legacy",
                actual_cost_micro=actual_cost,
                reservation_id=authorization.credit_reservation_id,
                selected_endpoint_id=selected_endpoint.id,
                model_id=generation_model_id,
                selected_usage_type=str(selected_usage_type),
                settle_body=intent_body,
                auto_refill_workspace_id=(
                    authorization.workspace_id if refill_required else None
                ),
            )
        except Exception:
            logger.error(
                "settle outbox enqueue failed authorization_id=%s",
                authorization.id,
                exc_info=True,
            )

    if marked_row:
        return _settle_marked_authorization(
            authorization, settle_intent=settle_intent, typed_store=_typed_store, settings=settings,
        )
    # Happy path: the intent, the charge, the done-mark and the benchmark in
    # ONE commit. Any failure (declined, aborted, deadline, unknown outcome)
    # falls through to the durable two-commit settle below; the store method
    # documents why an unknown outcome is safe to follow with it. A transient
    # failure whose fallback enqueue inserts the intent goes to the drain.
    if authorization.fastpath_envelope is not None and _typed_store is not None:
        # The fast path's pilot (docs/design/fast-admission-pilot.md): the
        # hold is a lease's, so the terminal goes to the front door and then
        # the records are written in one commit, the intent already
        # resolved as the one-commit settle writes it; no claim, no release.
        return _settle_leased_authorization(
            authorization,
            settings=settings,
            success=success,
            actual_cost=actual_cost,
            selected_usage_type=selected_usage_type,
            generation=generation,
            refund_benchmark=refund_benchmark,
            settle_intent=settle_intent,
            typed_store=_typed_store,
            background_tasks=background_tasks,
            customer_billing_event=is_customer_billing_event,
            generation_model_id=generation_model_id,
            generation_provider=generation_provider,
        )
    one_commit_result: TypedFinalizeResult | None = None
    one_commit_ms = 0.0
    # The one-commit attempt lost to the store (contention, deadline,
    # overload) rather than declining: its counter rows are hot.
    one_commit_transient = False
    enqueue_outcome: str | None = None
    settle_one_commit = (
        getattr(_typed_store, "typed_settle_one_commit_result", None) if is_typed else None
    )
    one_commit_attempted = settle_intent is not None and callable(settle_one_commit)
    if settle_intent is not None and callable(settle_one_commit):
        one_commit_start = perf_counter()
        try:
            with gateway_phase("store_ms", after="post_commit_ms"):
                one_commit_result = cast(
                    TypedFinalizeResult | None,
                    settle_one_commit(
                        authorization.id,
                        settle_intent=settle_intent,
                        success=success,
                        actual_microdollars=actual_cost,
                        selected_usage_type=selected_usage_type,
                        generation=generation,
                        user_model_payout=user_model_payout,
                        app_markup_payout=app_markup_payout,
                        custom_model_markup_payout=custom_model_markup_payout,
                        authorization_snapshot=authorization_snapshot,
                        refund_benchmark=refund_benchmark,
                        # The same refill grace the enqueue below would use.
                        intent_initial_delay_seconds=60,
                    ),
                )
        except Exception as exc:
            one_commit_transient = (
                settings.settle_contention_defers_to_drain and is_transient_store_error(exc)
            )
            logger.warning(
                "one-commit settle failed; %s authorization_id=%s",
                "recording the intent for the drain"
                if one_commit_transient
                else "using the durable two-commit settle",
                authorization.id,
                exc_info=True,
            )
        one_commit_ms = (perf_counter() - one_commit_start) * 1000
    if one_commit_result is not None:
        assert settle_intent is not None
        durable_intent = settle_intent
        # The intent committed, already resolved, with its refill attachment.
        outbox_enqueued = True
        refill_attached = (
            not refill_required
            or settle_intent.auto_refill_workspace_id == authorization.workspace_id
        )
    elif settle_intent is not None:
        enqueue_start = perf_counter()
        try:
            settle_outbox = spanner_settle_outbox()
            enqueue_outcome = settle_outbox.enqueue(
                settle_intent,
                # Grace so inline finalize wins the benign race; the drain only
                # sees rows whose inline attempt is dead >=60s, avoiding replays.
                # A contended one commit leaves an inserted intent to the drain
                # with no inline finalize to race, so it is due at once; its
                # refill keeps the grace, so it follows the charge.
                initial_delay_seconds=0 if one_commit_transient else 60,
                refill_delay_seconds=60,
            )
            # The intent is durable at this exact point. Any later attachment,
            # inline-finalize, or response-side failure must report
            # intent_durable rather than inviting the enclave to infer that no
            # settlement record exists.
            outbox_enqueued = True
            # A leased/terminal row can differ from this attempt. Report only
            # the frozen intent that actually became durable, never this retry's
            # newly calculated price when enqueue preserved an older row.
            if enqueue_outcome in {ENQ_INSERTED, ENQ_REFRESHED}:
                durable_intent = settle_intent
            else:
                try:
                    durable_intent = settle_outbox.get(authorization.id, intent_kind)
                except Exception:
                    # A reporting lookup must not skip refill attachment or
                    # change whether the existing inline finalize is attempted.
                    logger.warning(
                        "durable settlement reporting lookup failed authorization_id=%s",
                        authorization.id,
                        exc_info=True,
                    )
            if settings.async_settle_protection and durable_intent is not None and durable_intent.async_version == 1:
                from trusted_router.services.async_settle_handler import finish

                # A concurrent async INSERT won. Discard all newly priced inputs.
                # Frozen apply uses the ordinary finalize and the original amount.
                finish(durable_intent, settle_outbox, surface=settings.service_surface, origin="older")
                winner = STORE.get_gateway_authorization(authorization.id)
                if winner is None or not winner.settled:
                    raise api_error(503, "Settlement is pending", ErrorType.SERVICE_UNAVAILABLE)
                return {"data": _already_settled_gateway_data(winner)}
            if refill_required:
                # A matching fresh INSERT already committed the attachment.
                # Pre-cutover combined rows have no refill columns. Attaching is
                # an independent NULL -> pending transition, so it is safe even
                # when the settlement row is actively leased or terminal.
                refill_attached = (
                    enqueue_outcome == ENQ_INSERTED
                    and settle_intent.auto_refill_workspace_id == authorization.workspace_id
                )
                if not refill_attached:
                    refill_attached = settle_outbox.attach_auto_refill(
                        authorization.id,
                        authorization.workspace_id,
                        initial_delay_seconds=60,
                    )
                if not refill_attached:
                    raise RuntimeError("settlement auto-refill attachment was not confirmed")
        except Exception:
            logger.error(
                "settle outbox enqueue failed authorization_id=%s",
                authorization.id,
                exc_info=True,
            )
        enqueue_ms = (perf_counter() - enqueue_start) * 1000

    if refill_required and not refill_attached:
        if outbox_enqueued:
            logger.error(
                "settlement deferred after refill attachment failure "
                "authorization_id=%s",
                authorization.id,
            )
            return {"data": _intent_durable_gateway_data(authorization, durable_intent)}
        raise api_error(
            503,
            "Settlement refill durability is temporarily unavailable",
            ErrorType.SERVICE_UNAVAILABLE,
        )

    if (
        is_typed
        and getattr(_typed_store, "request_record_write_mode", "legacy") == "typed"
        and settings.settle_outbox_enabled
        and not outbox_enqueued
    ):
        raise api_error(
            503,
            "Settlement durability is temporarily unavailable",
            ErrorType.SERVICE_UNAVAILABLE,
        )

    if (
        one_commit_transient
        and outbox_enqueued
        and enqueue_outcome == ENQ_INSERTED
        and durable_intent is not None
    ):
        # The one-commit settle lost to the store on the workspace's and key's
        # counter rows, and the intent this delivery inserted is durable (an
        # insert proves the one-commit did not land). An inline finalize would
        # spend the rest of the route's budget on the same hot rows, doubling
        # the contention that failed it (2026-11-02: every settle in an
        # 8-minute burst on one workspace did both, ~18 s each). Leave it to
        # the drain, as an inline finalize failure does; the drain's accepted
        # losses (settle_outbox_drain.py, SF7) apply to these settles too.
        logger.warning(
            "settlement deferred to the drain after a contended one-commit "
            "settle authorization_id=%s",
            authorization.id,
        )
        _release_user_model_slot_safely(authorization)
        logger.info(
            "settle timing authorization_id=%s success=%s origin=%s total_ms=%.1f "
            "auth_ms=%.1f enqueue_ms=%.1f finalize_ms=%.1f mark_ms=%.1f "
            "commit_path=%s one_commit_ms=%.1f boot_auth=%s",
            authorization.id,
            success,
            "typed",
            (perf_counter() - timing_start) * 1000,
            auth_ms,
            enqueue_ms,
            0.0,
            0.0,
            "deferred",
            one_commit_ms,
            boot_auth_outcome,
        )
        return {"data": _intent_durable_gateway_data(authorization, durable_intent)}

    finalize_start = perf_counter()
    finalize_result = TypedFinalizeResult(
        finalized=False,
        activity_indexed=False,
    )
    if one_commit_result is not None:
        finalize_result = one_commit_result
        finalized = finalize_result.finalized
    elif is_typed:
        assert _typed_store is not None
        # Typed finalize atomically commits billing, the bounded generation
        # record, and the ClickHouse delivery intent. Benchmark delivery
        # happens after that commit.
        result_method = getattr(
            _typed_store,
            "typed_finalize_gateway_authorization_result",
            None,
        )
        if callable(result_method):
            try:
                with gateway_phase("store_ms", after="post_commit_ms"):
                    finalize_result = cast(
                        TypedFinalizeResult,
                        result_method(
                            authorization.id,
                            authorization_snapshot=authorization_snapshot,
                            success=success,
                            actual_microdollars=actual_cost,
                            selected_usage_type=selected_usage_type,
                            generation=generation,
                            user_model_payout=user_model_payout,
                            app_markup_payout=app_markup_payout,
                            custom_model_markup_payout=custom_model_markup_payout,
                            defer_post_commit=(
                                functools.partial(defer_post_commit, background_tasks)
                                if background_tasks is not None else None
                            ),
                            # Resolve the durable intent in the finalize commit
                            # itself (docs/design/durable-settle-outbox.md §7).
                            settle_outbox_done=(
                                (authorization.id, intent_kind)
                                if settings.settle_outbox_enabled and outbox_enqueued
                                else None
                            ),
                        ),
                    )
            except Exception:
                if not outbox_enqueued:
                    raise
                logger.exception(
                    "settlement deferred after inline finalize failure "
                    "authorization_id=%s",
                    authorization.id,
                )
                return {"data": _intent_durable_gateway_data(authorization, durable_intent)}
        else:
            try:
                with gateway_phase("store_ms", after="post_commit_ms"):
                    finalized_legacy_contract = _typed_store.typed_finalize_gateway_authorization(
                        authorization.id,
                        success=success,
                        actual_microdollars=actual_cost,
                        selected_usage_type=selected_usage_type,
                        generation=generation,
                        user_model_payout=user_model_payout,
                        app_markup_payout=app_markup_payout,
                        custom_model_markup_payout=custom_model_markup_payout,
                    )
            except Exception:
                if not outbox_enqueued:
                    raise
                logger.exception(
                    "settlement deferred after inline finalize failure "
                    "authorization_id=%s",
                    authorization.id,
                )
                return {"data": _intent_durable_gateway_data(authorization, durable_intent)}
            finalize_result = TypedFinalizeResult(
                finalized=finalized_legacy_contract,
                activity_indexed=finalized_legacy_contract,
            )
        finalized = finalize_result.finalized
    else:
        try:
            with gateway_phase("store_ms", after="post_commit_ms"):
                finalized = STORE.finalize_gateway_authorization(
                    authorization.id,
                    success=success,
                    actual_microdollars=actual_cost,
                    selected_usage_type=selected_usage_type,
                    generation=generation,
                )
        except Exception:
            if not outbox_enqueued:
                raise
            logger.exception(
                "settlement deferred after inline finalize failure authorization_id=%s",
                authorization.id,
            )
            return {"data": _intent_durable_gateway_data(authorization, durable_intent)}
        if finalized:
            _credit_user_model_payout_safely(
                authorization,
                success=success,
                payout=user_model_payout,
            )
            _credit_app_markup_payout_safely(
                authorization,
                success=success,
                payout=app_markup_payout,
            )
            _credit_custom_model_markup_payout_safely(
                authorization,
                success=success,
                payout=custom_model_markup_payout,
            )
        finalize_result = TypedFinalizeResult(
            finalized=finalized,
            activity_indexed=finalized,
        )
    finalize_ms = (
        one_commit_ms
        if one_commit_result is not None
        else (perf_counter() - finalize_start) * 1000
    )
    _release_user_model_slot_safely(authorization)
    if not finalized:
        # §3/§6/§7: leave the row pending on purpose. Inline's False only says
        # "claim lost"; it cannot distinguish a charged replay from reaper-free
        # lost charge. The drain's apply_frozen_settle outcome disambiguates, and
        # marking done here would silently swallow a lost charge.
        # No timing line for replays: they would dominate the latency dataset
        # with noise instead of measuring full settle/refund work.
        try:
            refreshed = STORE.get_gateway_authorization(authorization.id) or authorization
        except Exception:
            if outbox_enqueued:
                logger.exception(
                    "settlement disposition read failed after durable intent "
                    "authorization_id=%s",
                    authorization.id,
                )
                return {"data": _intent_durable_gateway_data(authorization, durable_intent)}
            raise
        if refreshed.settled:
            return {"data": _already_settled_gateway_data(refreshed)}
        if settings.async_settle_protection and getattr(STORE, "_database", None) is not None:
            # The atomic async fence can reject a rolling synchronous writer
            # while the reservation remains open. Resolve its frozen winner,
            # including when the ordinary outbox feature flag has rolled back.
            from trusted_router.services.async_settle_handler import finish

            existing_outbox = spanner_settle_outbox()
            for existing_kind in (intent_kind, "refund" if success else "settle"):
                existing_intent = existing_outbox.get(authorization.id, existing_kind)
                if existing_intent is not None and existing_intent.async_version == 1:
                    finish(existing_intent, existing_outbox, surface=settings.service_surface, origin="older")
                    winner = STORE.get_gateway_authorization(authorization.id)
                    if winner is not None and winner.settled:
                        return {"data": _already_settled_gateway_data(winner)}
        if outbox_enqueued:
            return {"data": _intent_durable_gateway_data(refreshed, durable_intent)}
        return {"data": _already_settled_gateway_data(refreshed)}
    _record_user_model_gateway_outcome_safely(
        authorization,
        success=success,
        error_status=body.error_status,
        error_type=body.error_type,
    )
    # A held route is routed to no more, so its settlement teaches routing nothing.
    if success and not held_route and body.route_type in {"chat.completions", "responses", "messages"}:
        if (body.streamed and not body.usage_estimated and body.first_token_seconds
                and body.elapsed_seconds and body.elapsed_seconds > body.first_token_seconds
                and body.output_count > 1):
            ROUTING_STATE.observe(
                selected_endpoint.id, authorization.region or "",
                latency=body.first_token_seconds,
                throughput=(body.output_count - 1) / (body.elapsed_seconds - body.first_token_seconds),
            )
        # Only a successful, committed selected route can refresh affinity.
        # Implicit sessions need an observed, discounted cache hit.
        discounted_cache = any(
            tier.prompt_cached_price_microdollars_per_million_tokens is not None
            and tier.prompt_cached_price_microdollars_per_million_tokens < tier.prompt_price_microdollars_per_million_tokens
            for tier in selected_endpoint.price_tiers
        )
        if body.cache_affinity_key and (body.cache_affinity_explicit or (cache_read > 0 and discounted_cache)):
            ROUTING_STATE.remember(
                (authorization.key_hash, authorization.requested_model_id or authorization.model_id,
                 authorization.region or "", body.cache_affinity_key),
                selected_endpoint.id,
            )
    mark_ms = 0.0
    if settings.settle_outbox_enabled and outbox_enqueued and finalize_result.activity_indexed:
        if finalize_result.outbox_marked is not None:
            # Resolved inside the finalize commit; mark_ms stays 0.0 so the
            # timing line keeps its shape (finalize_ms now includes the mark).
            if not finalize_result.outbox_marked:
                logger.info(
                    "settle outbox done mark skipped authorization_id=%s intent_kind=%s; "
                    "row leased or already resolved; drain will re-derive done",
                    authorization.id,
                    intent_kind,
                )
        else:
            # Legacy finalize contract: the intent was not resolved in the
            # finalize commit, so resolve it here as before.
            mark_start = perf_counter()
            try:
                marked = spanner_settle_outbox().mark(authorization.id, intent_kind, done=True)
                if marked is None:
                    logger.info(
                        "settle outbox done mark skipped authorization_id=%s "
                        "intent_kind=%s; row leased or already resolved; drain will "
                        "re-derive done",
                        authorization.id,
                        intent_kind,
                    )
            except Exception:
                # Safe to swallow: §7 says a crash/failure after inline finalize
                # leaves a pending replay, and the drain will re-derive done via
                # ALREADY_SETTLED_WITH_CHARGE / ALREADY_SETTLED_LEGACY.
                logger.error(
                    "settle outbox done mark failed authorization_id=%s",
                    authorization.id,
                    exc_info=True,
                )
            mark_ms = (perf_counter() - mark_start) * 1000
    elif finalized and settings.settle_outbox_enabled and outbox_enqueued:
        logger.warning(
            "settle activity index pending repair authorization_id=%s",
            authorization.id,
        )

    if success and is_customer_billing_event and selected_usage_type == UsageType.CREDITS:
        _schedule_auto_refill(
            authorization.workspace_id,
            authorization.id,
            settings,
            background_tasks,
        )
    if success and is_customer_billing_event:
        _schedule_successful_settle_followups(
            authorization,
            settings=settings,
            background_tasks=background_tasks,
            model=generation_model_id,
            provider=generation_provider,
        )
    if success and generation is not None:
        # Keep S27 before the reply: successful enqueue is durable today and
        # there is no durable replay intent for a skipped broadcast enqueue.
        # Moving this to BackgroundTasks would lose jobs on process restart.
        # Customers' webhooks must not gain a new object silently: the
        # correlation id is useful to them, the client telemetry object is not.
        broadcast_settle_body = dict(settle_body)
        broadcast_settle_body.pop("client", None)
        # App attribution is frozen from the key at authorize. Never let a
        # caller-supplied root field become forgeable broadcast metadata.
        broadcast_settle_body.pop("app_id", None)
        broadcast_settle_body.pop("price_tier_input_tokens", None)
        broadcast_settle_body.pop("cache_creation_1h_input_tokens", None)
        try:
            enqueue_metadata_broadcast(generation, settle_body=broadcast_settle_body)
            broadcast_enqueued = True
        except Exception:
            # Billing is already committed. Metadata observability is
            # best-effort and must never rewrite a successful settlement as a
            # retryable 5xx, which could make the enclave replay billed work.
            logger.error(
                "broadcast_metadata_enqueue_failed generation_id=%s workspace_id=%s",
                generation.id,
                generation.workspace_id,
                exc_info=True,
            )
            broadcast_enqueued = False
        if broadcast_enqueued and should_drain_inline(settings) and background_tasks is not None:
            background_tasks.add_task(
                drain_broadcast_queue,
                settings=settings,
            )
        elif broadcast_enqueued and should_drain_inline(settings):
            drain_broadcast_queue(settings=settings)
    if refund_benchmark is not None and one_commit_result is None:
        # A one-commit refund already recorded this sample in its money commit.
        try:
            if background_tasks is not None:
                defer_post_commit(
                    background_tasks,
                    _record_refund_benchmark_safely,
                    refund_benchmark,
                    authorization.id,
                )
            else:
                _record_refund_benchmark_safely(refund_benchmark, authorization.id)
        except Exception:
            logger.warning(
                "provider benchmark write failed after refund finalize "
                "authorization_id=%s",
                authorization.id,
                exc_info=True,
            )

    total_ms = (perf_counter() - timing_start) * 1000
    # Request-log latency minus total_ms ~= Cloud Run queue + transport time;
    # that subtraction is the point of this line (2026-07-05 latency investigation).
    logger.info(
        "settle timing authorization_id=%s success=%s origin=%s total_ms=%.1f "
        "auth_ms=%.1f enqueue_ms=%.1f finalize_ms=%.1f mark_ms=%.1f "
        "commit_path=%s one_commit_ms=%.1f boot_auth=%s",
        authorization.id,
        success,
        "typed" if is_typed else "legacy",
        total_ms,
        auth_ms,
        enqueue_ms,
        finalize_ms,
        mark_ms,
        # one_commit: enqueue+finalize+mark in one commit. fallback: that
        # attempt was declined or failed (its time is one_commit_ms) and the
        # durable two-commit settle ran. two_commit: never attempted.
        # deferred (logged where it returns): the attempt lost to the store
        # and the drain charges the intent.
        (
            "one_commit"
            if one_commit_result is not None
            else "fallback" if one_commit_attempted else "two_commit"
        ),
        one_commit_ms,
        boot_auth_outcome,
    )
    return {
        "data": {
            "authorization_id": authorization.id,
            "settled": True,
            "disposition": "finalized",
            "finalization_outcome": "settled" if success else "refunded",
            "generation_id": generation_id,
            **money_pair("cost", actual_cost),
            "usage_type": selected_usage_type.value,
            "limit_usage_type": authorization.usage_type.value,
            "model": generation_model_id,
            "endpoint_id": selected_endpoint.id,
            "provider": generation_provider,
            "region": authorization.region,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "reasoning_tokens": int(body.reasoning_tokens or 0),
            "cache_read_input_tokens": int(body.cache_read_input_tokens or 0),
        }
    }


def _credit_user_model_payout_safely(
    authorization: Any,
    *,
    success: bool,
    payout: UserModelPayout | None,
) -> None:
    if not success or payout is None or payout.amount_microdollars <= 0:
        return
    try:
        STORE.credit_user_earnings(
            payout.owner_user_id,
            payout.amount_microdollars,
            user_model_payout_event_id(authorization.id),
            custom_model_id=payout.model_id,
            payer_workspace_id=payout.payer_workspace_id,
        )
    except Exception:
        logger.error(
            "user_model_payout_failed authorization_id=%s owner=%s",
            authorization.id,
            payout.owner_user_id,
            exc_info=True,
        )


def _credit_app_markup_payout_safely(
    authorization: Any,
    *,
    success: bool,
    payout: AppMarkupPayout | None,
) -> None:
    if not success or payout is None or payout.amount_microdollars <= 0:
        return
    try:
        STORE.credit_user_earnings(
            payout.owner_user_id,
            payout.amount_microdollars,
            app_markup_payout_event_id(authorization.id),
            custom_model_id=payout.app_id,
            payer_workspace_id=payout.payer_workspace_id,
        )
    except Exception:
        logger.error(
            "app_markup_payout_failed authorization_id=%s owner=%s",
            authorization.id,
            payout.owner_user_id,
            exc_info=True,
        )


def _credit_custom_model_markup_payout_safely(
    authorization: Any,
    *,
    success: bool,
    payout: CustomModelMarkupPayout | None,
) -> None:
    if not success or payout is None or payout.amount_microdollars <= 0:
        return
    try:
        STORE.credit_user_earnings(
            payout.owner_user_id,
            payout.amount_microdollars,
            custom_model_markup_payout_event_id(authorization.id),
            custom_model_id=payout.model_id,
            payer_workspace_id=payout.payer_workspace_id,
        )
    except Exception:
        logger.error(
            "custom_model_markup_payout_failed authorization_id=%s owner=%s",
            authorization.id,
            payout.owner_user_id,
            exc_info=True,
        )


def _release_user_model_slot_safely(authorization: Any) -> None:
    model_id = authorization.user_provided_model_id
    if not model_id:
        return
    try:
        release_user_model_slot(model_id, authorization.id)
    except Exception:
        logger.warning(
            "user_model_slot_release_failed authorization_id=%s model_id=%s",
            authorization.id,
            model_id,
            exc_info=True,
        )


def _record_user_model_gateway_outcome_safely(
    authorization: Any,
    *,
    success: bool,
    error_status: int | None,
    error_type: str | None,
) -> None:
    model_id = authorization.user_provided_model_id
    if not model_id:
        return
    dispatch_success: bool | None = True if success else None
    if not success and is_owner_fault(error_status, error_type):
        dispatch_success = False
    if dispatch_success is None:
        return
    try:
        record_user_model_gateway_result(
            model_id,
            success=dispatch_success,
        )
    except Exception:
        # Deleting or renaming the live model never invalidates frozen billing.
        logger.warning(
            "user_model_dispatch_result_failed authorization_id=%s model_id=%s",
            authorization.id,
            model_id,
            exc_info=True,
        )


_fastpath_client: _fastpath.FrontDoorClient | None = None
_fastpath_check_client: _fastpath.FrontDoorClient | None = None
_fastpath_client_lock = threading.Lock()
_fastpath_check_client_lock = threading.Lock()


def _fastpath_front_door(settings: Settings) -> _fastpath.FrontDoorClient | None:
    """The pilot's front door client (docs/design/fast-admission-pilot.md),
    built once over the store's Spanner database, which holds the fleet's
    membership; None without one, which is no pilot."""
    global _fastpath_client  # noqa: PLW0603 - one client per process, as the federation client
    if _fastpath_client is not None:
        return _fastpath_client
    with _fastpath_client_lock:
        if _fastpath_client is None:
            _fastpath_client = _new_front_door(settings)
    return _fastpath_client


def _fastpath_checks(settings: Settings) -> _fastpath.FrontDoorClient | None:
    """A client for the questions of a comparison. A refusal waits for the answer
    to its own, and no other request for any: what they find of a front door, and
    the workers and connections that they take, are nothing to the calls of the
    other one."""
    global _fastpath_check_client  # noqa: PLW0603 - one client per process
    with _fastpath_check_client_lock:
        if _fastpath_check_client is None:
            _fastpath_check_client = _new_front_door(settings)
    return _fastpath_check_client


def _new_front_door(settings: Settings) -> _fastpath.FrontDoorClient | None:
    database = getattr(STORE, "_database", None)
    if database is None:
        return None
    return _fastpath.FrontDoorClient(
        _fastpath.SpannerFrontDoors(database),
        timeout_seconds=settings.fastpath_front_door_timeout_seconds,
        names_every_row=settings.fastpath_marked_settles,
    )


_fastpath_switch: _fastpath.EnabledWorkspaceCopy | None = None
_fastpath_switch_lock = threading.Lock()


def _fastpath_switch_copy(settings: Settings) -> _fastpath.EnabledWorkspaceCopy | None:
    """All mode's per-process copy of the switch's enabled rows
    (docs/design/fast-admission-widening.md section 11, PR 5), built and
    started on first use, over the store's Spanner database. None, and
    nothing read, unless the pilot is on in all mode and this process's
    serving region is a pilot region; None without a database, which then
    enables nobody."""
    global _fastpath_switch  # noqa: PLW0603 - one copy per process, as the front door client
    if not (settings.fastpath_pilot_enabled and settings.fastpath_pilot_all
            and settings.effective_serving_region in settings.fastpath_pilot_region_ids):
        return None
    if _fastpath_switch is not None:
        return _fastpath_switch
    database = getattr(STORE, "_database", None)
    if database is None:
        return None
    with _fastpath_switch_lock:
        if _fastpath_switch is None:
            copy = _fastpath.EnabledWorkspaceCopy(_fastpath.spanner_enabled_workspaces(database))
            copy.start()
            _fastpath_switch = copy
    return _fastpath_switch


def _fastpath_admission(
    settings: Settings,
    *,
    workspace_id: str,
    authorization_id: str,
    estimate: int,
    stream: bool,
    standard_endpoint_pricing: bool,
    credit_funded: bool,
    boot_verified: bool,
    boot_kid: str | None,
    service_tier: str | None,
    federated: bool,
    monitor_key: bool,
    key_capped: bool,
    budget_strict: bool,
    app_markup: bool,
    records_durable: bool,
    stage_d_reason: str | None = None,
    heartbeat_declared: bool = False,
    hold_is_ceiling: bool = False,
    ceiling: int = 0,
    admission: str = "",
) -> _fastpath.Admitted | None:
    """The pilot's admission, or None for today's path. The region is this
    control plane's own: the front doors are reachable from the region the
    fast path's nodes are in, whatever region the request routes to. A
    stream passed over logs the condition of section 5.1 it failed
    (docs/design/fast-admission-streams.md). ``ceiling`` is a stream's
    ceiling above its hold (``fastpath_frontdoor.stream_ceiling``), passed to
    the front door only when set, so with ``fastpath_stream_ceiling`` off the
    call is the one from before the setting. ``admission`` is what a row whose
    settles may be marked is admitted with, for its envelope to be sealed with."""
    def stream_reason() -> str | None:
        return _fastpath.pilot_stream_reason(
            streams_enabled=settings.fastpath_pilot_streams,
            stage_d_reason=stage_d_reason,
            heartbeat_declared=heartbeat_declared,
            snapshot_booking=settings.reap_snapshot_booking_enabled,
            hold_is_ceiling=hold_is_ceiling,
        )

    # Read only in all mode and a pilot region; elsewhere None, read nowhere.
    switch = _fastpath_switch_copy(settings)
    reason = _fastpath.pilot_reason(
        enabled=settings.fastpath_pilot_enabled,
        workspace_id=workspace_id,
        pilot_workspace_ids=settings.fastpath_pilot_workspace_ids,
        region=settings.effective_serving_region,
        pilot_region_ids=settings.fastpath_pilot_region_ids,
        federated=federated,
        # The workspaces the edge policy publishes as
        # async_settle_shadow_workspaces, whatever the shadow's own gates say.
        async_shadow=workspace_id in settings.async_settle_shadow_workspace_ids,
        monitor_key=monitor_key,
        stream=stream,
        standard_endpoint_pricing=standard_endpoint_pricing,
        credit_funded=credit_funded,
        boot_verified=boot_verified and bool(boot_kid),
        service_tier=service_tier,
        key_capped=key_capped,
        budget_strict=budget_strict,
        app_markup=app_markup,
        records_durable=records_durable,
        streams_enabled=settings.fastpath_pilot_streams,
        stage_d_reason=stage_d_reason,
        heartbeat_declared=heartbeat_declared,
        snapshot_booking=settings.reap_snapshot_booking_enabled,
        hold_is_ceiling=hold_is_ceiling,
        pilot_all=settings.fastpath_pilot_all,
        pilot_exclude_ids=settings.fastpath_pilot_exclude_ids,
        switch_enabled=switch is not None and switch.enables(workspace_id),
    )
    if reason is not None:
        # The pass-over line names the pilot's own workspaces only: the
        # explicit set's, or in all mode the covered ones the switch copy
        # enables (however old the copy), never every workspace.
        if settings.fastpath_pilot_enabled and (
            switch is not None and settings.fastpath_covers(workspace_id) and switch.lists(workspace_id)
            if settings.fastpath_pilot_all
            else workspace_id in settings.fastpath_pilot_workspace_ids
        ):
            if reason == "stream":
                reason = stream_reason() or reason
            logger.info("fastpath pilot passed over reason=%s workspace_id=%s", reason, workspace_id)
        return None
    client = _fastpath_front_door(settings)
    if client is None:
        return None
    assert boot_kid is not None
    started = perf_counter()
    only_when_set: dict[str, Any] = {
        **({"ceiling": int(ceiling)} if ceiling else {}), **({"admission": admission} if admission else {})}
    admitted = client.authorize(
        workspace_id=workspace_id,
        request=authorization_id,
        estimate=int(estimate),
        stream=stream,
        boot=boot_kid.encode("utf-8"),
        **only_when_set,
    )
    logger.info(
        "fastpath pilot authorize %s workspace_id=%s authorization_id=%s ms=%.1f",
        "admitted" if admitted is not None else "passed",
        workspace_id,
        authorization_id,
        (perf_counter() - started) * 1000,
    )
    return admitted


def _fastpath_release_after_failure(
    settings: Settings, admitted: _fastpath.Admitted, *, authorization_id: str, boot_kid: str | None,
) -> None:
    """A hold admitted under a lease whose authorization row was not
    written: refunded at once, best effort, so the hold ends now rather
    than when the lease drains. A refund that cannot be sent is logged; the
    hold then ends with the lease (docs/design/fast-admission-pilot.md)."""
    from trusted_router.services import fastpath_settle

    client = _fastpath_front_door(settings)
    if client is None:
        return
    try:
        boot = fastpath_settle.boot_binding(boot_kid, authorization_id=authorization_id)
        terminal = client.refund(envelope=admitted.envelope, money={"boot": boot, "charge": 0, "estimate": 0})
    except _fastpath.FrontDoorUnavailable:
        logger.error("fastpath pilot hold not released after a failed insert authorization_id=%s", authorization_id)
        return
    except Exception:  # noqa: BLE001 - a release after a failure must not mask the failure
        logger.exception("fastpath pilot release after a failed insert authorization_id=%s", authorization_id)
        return
    if terminal.status in {_fastpath.WON, _fastpath.SETTLED, _fastpath.RECORDED}:
        logger.warning(
            "fastpath pilot hold released after a failed insert authorization_id=%s status=%s",
            authorization_id,
            terminal.status,
        )
        return
    # failed, invalid: the hold was not given back; it ends with the lease
    # (docs/design/fast-admission-pilot.md, what is not in the pilot).
    logger.error(
        "fastpath pilot hold NOT released after a failed insert authorization_id=%s status=%s",
        authorization_id,
        terminal.status,
    )


def _settle_marked_authorization(
    authorization: GatewayAuthorization,
    *,
    settle_intent: SettleOutboxRow | None,
    typed_store: Any,
    settings: Settings,
) -> dict[str, Any]:
    """A marked row's settle on the older wire (services/fastpath_marked.py): the
    lease is asked, and what it decided is the answer. Until it has decided the
    answer is a 503 and nothing is kept here, since any answer below 400 ends the
    gateway's copy. `settle_intent` holds the settle's frozen inputs, and is not
    written."""
    from trusted_router.services import fastpath_marked
    from trusted_router.services.async_settle_handler import marked_settle_undecided, unavailable

    if settle_intent is None:
        raise unavailable("lease_undecided")
    # For a second-marked open row whose settle names an endpoint the catalog
    # no longer lists, heartbeats live in the lease rather than the row, so
    # Python does not take the retired endpoint as found by itself: it sends
    # it to the owner to check against the hold's heartbeats.
    check_endpoint = (
        settle_intent.selected_endpoint_id
        if not authorization.settled
        and settle_intent.selected_endpoint_id is not None
        and fastpath_marks.marks_heartbeats(authorization.lease_mark)
        and endpoint_for_id(settle_intent.selected_endpoint_id) is None
        else None
    )
    try:
        answer = fastpath_marked.settle(
            _fastpath_front_door(settings), STORE, typed_store, authorization, settle_intent, origin="older",
            settings=settings, endpoint=check_endpoint,
        )
    except fastpath_marked.Undecided as undecided:
        if undecided.endpoint_mismatch:
            logger.warning(
                "billing.settle_endpoint_not_in_this_catalog authorization_id=%s "
                "endpoint_id=%s kind=%s",
                _log_value(authorization.id),
                _log_value(check_endpoint or settle_intent.selected_endpoint_id),
                "settle",
            )
            raise unavailable(SETTLE_ENDPOINT_NOT_IN_THIS_CATALOG) from None
        raise marked_settle_undecided(undecided, authorization.id) from None
    if not answer.ours:
        return {"data": _already_settled_gateway_data(answer.authorization)}
    return {"data": fastpath_marked.finished(answer.authorization, settle_intent)}


def _settle_leased_authorization(
    authorization: GatewayAuthorization,
    *,
    settings: Settings,
    success: bool,
    actual_cost: int,
    selected_usage_type: UsageType | str,
    generation: Generation | None,
    refund_benchmark: ProviderBenchmarkSample | None,
    settle_intent: SettleOutboxRow | None,
    typed_store: Any,
    background_tasks: BackgroundTasks | None,
    customer_billing_event: bool,
    generation_model_id: str,
    generation_provider: str,
) -> dict[str, Any]:
    """The pilot's terminal (docs/design/fast-admission-pilot.md), durable
    first as today's two-commit settle: the settle-outbox intent is pending
    before the front door is asked, so a terminal the front door has not
    decided (an owner out of reach, a drain-log `recorded`, a winner of
    another kind) is answered as today's `intent_durable` and the drain asks
    again later, with the frozen charge. Decided, the records are written
    here in one commit with the intent resolved, and nothing booked: the
    lease did the booking. A decided success whose records this commit
    wrote schedules today's follow-ups (the acquisition milestones and any
    budget alert). Its auto-refill check waits for the lease's auditor to
    book the charge: on the internal surface it rides the intent, as
    today's does; where payments are owned, services/refill_followups makes
    it, for a customer's credit settle decided here, answered 503 after
    enqueue, reconciled as a charged winner, or left to the drain
    (_note_leased_refill)."""
    from trusted_router.services import fastpath_settle

    unavailable = api_error(
        503, "Settlement unavailable; retry", ErrorType.SERVICE_UNAVAILABLE, headers={"Retry-After": "1"},
    )
    if settle_intent is None:
        raise unavailable
    # When the settle arrived, for its count (services/leased_wire): read
    # before the lease is asked, which can take the time a ticket has left.
    arrived = dt.datetime.now(dt.UTC)
    charge = fastpath_settle.charge_for(success=success, actual_cost=actual_cost, selected_usage_type=selected_usage_type)
    intent = dataclasses.replace(settle_intent, actual_cost_micro=charge)
    try:
        enqueued = spanner_settle_outbox().enqueue(intent, initial_delay_seconds=60)
    except Exception:
        logger.exception("fastpath pilot intent enqueue failed authorization_id=%s", authorization.id)
        raise unavailable from None
    refill = functools.partial(
        _note_leased_refill, authorization, selected_usage_type=selected_usage_type,
        customer_billing_event=customer_billing_event,
    )
    # The pending intent fences the reaper (its transaction re-reads the
    # outbox guard); this read sees a reap that committed before it. Return
    # retryable unavailability whenever the live authorization cannot be read,
    # and keep the positive-cost pending answer only for a confirmed open row.
    # For a potentially charged customer settle, still record the follow-up
    # keyed by authorization id before answering 503: the intent is already
    # durable and services/refill_followups drops zero-cost and refunded
    # outcomes while waiting for booking evidence.
    try:
        current = STORE.get_gateway_authorization(authorization.id)
    except Exception:
        logger.exception("fastpath pilot terminal read failed authorization_id=%s", authorization.id)
        refill(charge)
        raise unavailable from None
    if current is None:
        refill(charge)
        raise unavailable
    if enqueued == ENQ_LEASED:
        if current.settled:
            refreshed = current
            if success and refreshed.zero_reap_at is not None:
                refreshed = _record_zero_reap_settle_route(
                    refreshed,
                    generation=generation,
                    typed_store=typed_store,
                    mark_intent=intent.intent_kind,
                    settings=settings,
                )
            elif (
                success
                and refreshed.zero_reap_at is None
                and refreshed.finalization_outcome not in {"refunded", "reaped_snapshot"}
            ):
                refill(int(refreshed.finalized_cost_microdollars or 0))
            _release_user_model_slot_safely(refreshed)
            return {"data": _already_settled_gateway_data(refreshed)}
        # A drain holds the row and the authorization is confirmed open: it
        # asks the front door itself.
        refill(charge)
        return {"data": _intent_durable_gateway_data(authorization, intent)}
    # A terminal authorization answers its stored disposition and the front
    # door is not asked: a reaped hold ends uncharged at its end of life.
    if enqueued == ENQ_EXISTS_TERMINAL or current.settled:
        if not current.settled and current.lease_mark is not None:
            # A refund's intent, done since a settle won. The lease's auditor has
            # not written that yet, and until then the answer is as it was.
            return {"data": _intent_durable_gateway_data(authorization, intent)}
        refreshed = current
        if success:
            refreshed = _record_zero_reap_settle_route(
                refreshed,
                generation=generation,
                typed_store=typed_store,
                mark_intent=intent.intent_kind,
                settings=settings,
            )
        if (
            success
            and refreshed.settled
            and refreshed.zero_reap_at is None
            and refreshed.finalization_outcome not in {"refunded", "reaped_snapshot"}
        ):
            refill(int(refreshed.finalized_cost_microdollars or 0))
        _release_user_model_slot_safely(refreshed)
        return {"data": _already_settled_gateway_data(refreshed)}
    authorization = current
    full: bytes | None = None
    if settings.fastpath_full_record and success:
        from trusted_router.services.settle_outbox_apply import frozen_generation_for_row

        # From the intent, as the drain builds it, so that both send the same bytes.
        full = fastpath_settle.record_or_short(authorization.id, lambda: fastpath_settle.full_record_v1(
            authorization,
            generation=frozen_generation_for_row(authorization, intent) or generation,
            charge=charge,
            usage_type=selected_usage_type,
        ))
    try:
        decision = fastpath_settle.forward_terminal(
            _fastpath_front_door(settings),
            authorization,
            success=success,
            charge=charge,
            generation=generation,
            full=full,
            origin="older",
        )
    except fastpath_settle.Undecided as undecided:
        logger.warning(
            "fastpath pilot terminal undecided, left to the drain authorization_id=%s why=%s",
            authorization.id,
            undecided,
        )
        refill(charge)
        return {"data": _intent_durable_gateway_data(authorization, intent)}
    settle_zero_reap = decision.zero_reap and success
    try:
        result = typed_store.typed_finalize_leased_result(
            authorization.id,
            success=decision.success,
            actual_microdollars=decision.charge,
            # A reap the lease decided records credits, whatever this terminal asked.
            selected_usage_type=(
                UsageType.CREDITS if decision.outcome is not None or decision.zero_reap else selected_usage_type
            ),
            generation=decision.generation,
            authorization_snapshot=authorization,
            refund_benchmark=refund_benchmark if not decision.success and not settle_zero_reap else None,
            mark_intent=None if settle_zero_reap else intent.intent_kind,
            outcome=decision.outcome,
            zero_reap=decision.zero_reap,
            reap_snapshot=decision.reap_snapshot,
        )
    except ZeroReapAuthorizationSettled as race:
        reread = race.authorization
        if success and reread.finalized_generation_id is None:
            reread = _record_zero_reap_settle_route(
                reread,
                generation=generation,
                typed_store=typed_store,
                mark_intent=intent.intent_kind,
                settings=settings,
            )
        _release_user_model_slot_safely(reread)
        return {"data": _already_settled_gateway_data(reread)}
    except Exception:
        # The lease took the charge and the intent is durable: the drain
        # writes the records, as today's two-commit settle defers after an
        # inline finalize failure. Also a drain that claimed the row first.
        logger.exception(
            "fastpath pilot records deferred after a decided terminal authorization_id=%s", authorization.id,
        )
        refill(decision.charge if decision.success and decision.outcome is None else 0)
        return {"data": _intent_durable_gateway_data(authorization, intent)}
    if result is None or settle_zero_reap:
        refreshed = STORE.get_gateway_authorization(authorization.id) or authorization
        if refreshed.settled and refreshed.zero_reap_at is not None:
            if success and refreshed.finalized_generation_id is None:
                refreshed = _record_zero_reap_settle_route(
                    refreshed,
                    generation=generation,
                    typed_store=typed_store,
                    mark_intent=intent.intent_kind,
                    settings=settings,
                )
        else:
            # Another finalizer (a drain, maybe one that owns no payments) wrote
            # it first; the pass reads what was booked.
            refill(decision.charge if decision.success and decision.outcome is None else 0)
        _release_user_model_slot_safely(refreshed)
        return {"data": _already_settled_gateway_data(refreshed)}
    _finalize, finalized = result
    _release_user_model_slot_safely(finalized)
    if decision.success and decision.outcome is None:
        leased_wire.settled(
            authorization, wire=leased_wire.WIRE_OLDER, settings=settings, arrived_at=arrived,
            closed=decision.closed,
        )
    if decision.success and decision.outcome is None and customer_billing_event:
        # The window usage is booked in the commit above, so an alert-only
        # key's crossing is visible to the alert check, as after today's settle.
        _schedule_successful_settle_followups(
            finalized,
            settings=settings,
            background_tasks=background_tasks,
            model=generation_model_id,
            provider=generation_provider,
        )
        refill(decision.charge)
    return {"data": _already_settled_gateway_data(finalized)}


def _settled_replay_response(
    authorization: GatewayAuthorization,
    *,
    body: GatewaySettleRequest,
    settings: Settings,
) -> dict[str, Any]:
    try:
        _v2_capture_hook(settings, authorization, body, None, None, replay=True)
    except Exception:  # noqa: S110 - observation entry cannot become a money failure
        pass
    if settings.async_settle_shadow_workspace_ids and authorization.workspace_id in settings.async_settle_shadow_workspace_ids:
        try:
            from trusted_router.services.async_settle_shadow import capture_prices
            capture_prices(
                authorization,
                _select_authorized_endpoint(authorization, body),
                billing_pricing_snapshot(authorization),
                model_catalog.MODEL_ENDPOINTS,
                prices_match_booking=False,
            )
        except Exception:  # noqa: S110 - replay diagnostics cannot affect billing
            pass
    _release_user_model_slot_safely(authorization)
    # No timing line for replays: they are ~one point-read and would dominate
    # the latency dataset with noise.
    return {"data": _already_settled_gateway_data(authorization)}


def _record_zero_reap_settle_route(
    authorization: GatewayAuthorization,
    *,
    generation: Generation | None,
    typed_store: Any,
    mark_intent: str | None = "settle",
    settings: Settings,
) -> GatewayAuthorization:
    if not (
        authorization.settled
        and authorization.zero_reap_at is not None
        and authorization.finalized_generation_id is None
        and generation is not None
    ):
        return authorization
    unavailable = api_error(
        503,
        "Settlement unavailable; retry",
        ErrorType.SERVICE_UNAVAILABLE,
        headers={"Retry-After": "1"},
    )
    record_zero_reap = getattr(typed_store, "typed_record_zero_reap_settle", None)
    if not callable(record_zero_reap):
        raise unavailable
    recorded: tuple[Any, GatewayAuthorization] | None = None
    try:
        recorded = record_zero_reap(
            authorization.id,
            generation=generation,
            mark_intent=mark_intent,
        )
    except ZeroReapAsyncIntentPresent as exc:
        from trusted_router.services.async_settle_handler import finish

        try:
            finish(exc.intent, spanner_settle_outbox(), surface=settings.service_surface, origin="older")
        except HTTPException as http_exc:
            if http_exc.status_code < 500:
                raise
            logger.warning(
                "zero-reap async delegation returned HTTP %s; reconciling authorization_id=%s",
                http_exc.status_code,
                authorization.id,
            )
        except ZeroReapIntentConflict as conflict:
            raise api_error(409, str(conflict), ErrorType.CONFLICT) from conflict
        except Exception:
            logger.exception(
                "zero-reap async delegation failed; reconciling authorization_id=%s",
                authorization.id,
            )
    except ZeroReapIntentConflict as exc:
        raise api_error(409, str(exc), ErrorType.CONFLICT) from exc
    except Exception:
        logger.exception(
            "zero-reap settle record failed; reconciling authorization_id=%s",
            authorization.id,
        )
    if recorded is not None:
        return recorded[1]
    try:
        winning = STORE.get_gateway_authorization(authorization.id)
    except Exception:
        winning = None
    if winning is not None and winning.settled and (
        winning.zero_reap_at is None or winning.finalized_generation_id is not None
    ):
        return winning
    raise unavailable from None


def _note_leased_refill(
    authorization: GatewayAuthorization,
    charge: int,
    *,
    selected_usage_type: UsageType | str,
    customer_billing_event: bool,
) -> None:
    """A customer's leased credit settle with a charge gets its auto-refill
    check where payments are owned (services/refill_followups), which waits
    for the lease's auditor to book it: a terminal decided here, one left to
    the drain (a drain holding an open row, undecided, or its records not
    written), one answered 503 after enqueue when the post-enqueue
    authorization read fails or returns missing (refill_followups drops
    zero-cost and refunded outcomes while waiting for booking evidence), or a
    confirmed charged winner written first by another finalizer. In memory, no
    read and no write; nothing on the internal surface, where the intent
    carries the check."""
    if not customer_billing_event or charge <= 0 or UsageType.coerce(selected_usage_type) != UsageType.CREDITS:
        return
    from trusted_router.services.refill_followups import FOLLOW_UPS

    FOLLOW_UPS.note(authorization.workspace_id, authorization.id)


def _schedule_successful_settle_followups(
    authorization: GatewayAuthorization,
    *,
    settings: Settings,
    background_tasks: BackgroundTasks | None,
    model: str,
    provider: str,
) -> None:
    """A customer's successful settle whose records this request committed:
    claim the acquisition milestones and send any budget alert. Both are
    best effort and run off the hot path when a background queue is given."""
    if background_tasks is not None:
        background_tasks.add_task(
            record_successful_api_call_safely,
            authorization.workspace_id,
            model=model,
            provider=provider,
        )
    else:
        record_successful_api_call_safely(
            authorization.workspace_id,
            model=model,
            provider=provider,
        )
    # Alert-mode budgets: email the owner when a window is crossed (never
    # blocks: the block happens at authorize for limit-mode keys).
    from trusted_router.services.budget_alerts import maybe_send_budget_alerts

    if background_tasks is not None:
        background_tasks.add_task(
            maybe_send_budget_alerts,
            api_key_hash=authorization.key_hash,
            workspace_id=authorization.workspace_id,
            settings=settings,
        )
    else:
        maybe_send_budget_alerts(
            api_key_hash=authorization.key_hash,
            workspace_id=authorization.workspace_id,
            settings=settings,
        )


def _already_settled_gateway_data(authorization: Any) -> dict[str, Any]:
    """Return the stable winner of a settle/refund race.

    The billing authorization payload is authoritative. Generation/activity
    mirrors may lag or fail after the Spanner money transaction commits, so
    their presence must never be used to distinguish a charge from a refund.
    """
    try:
        authorization = STORE.get_gateway_authorization(authorization.id) or authorization
    except Exception:
        # The caller already has an authoritative terminal record. A replay
        # lookup is useful for freshness, but it must not turn a known money
        # disposition into a retryable transport failure.
        logger.warning(
            "settlement replay refresh failed authorization_id=%s",
            authorization.id,
            exc_info=True,
        )
    outcome = str(authorization.finalization_outcome or "").strip().lower()
    data: dict[str, Any] = {
        "authorization_id": authorization.id,
        "settled": outcome in {"settled", "reaped_snapshot"},
        "already_settled": True,
        "disposition": _current_disposition(authorization),
        "finalization_outcome": outcome or "pending",
    }
    if outcome == "refunded":
        data.update(money_pair("cost", 0))
        return data
    if outcome not in {"settled", "reaped_snapshot"}:
        # Rolling records without the explicit outcome fail closed. A missing
        # analytics generation cannot be interpreted as a refund.
        return data
    if authorization.finalized_generation_id:
        data["generation_id"] = authorization.finalized_generation_id
    data.update(money_pair("cost", int(authorization.finalized_cost_microdollars or 0)))
    if authorization.finalized_usage_type:
        data["usage_type"] = authorization.finalized_usage_type
    if authorization.finalized_model_id:
        data["model"] = authorization.finalized_model_id
    if authorization.finalized_provider:
        data["provider"] = authorization.finalized_provider
    if authorization.finalized_region:
        data["region"] = authorization.finalized_region
    data["input_tokens"] = int(authorization.finalized_input_tokens or 0)
    data["output_tokens"] = int(authorization.finalized_output_tokens or 0)
    data["reasoning_tokens"] = int(authorization.finalized_reasoning_tokens or 0)
    data["cache_read_input_tokens"] = int(authorization.finalized_cached_input_tokens or 0)
    return data


def _current_disposition(authorization: Any) -> str:
    outcome = str(authorization.finalization_outcome or "").strip().lower()
    if outcome == "reaped_snapshot":
        return "reaped_snapshot"
    if authorization.settled:
        return "already_finalized"
    return "intent_durable"


def _gateway_authorization_kind(authorization: GatewayAuthorization) -> str:
    if authorization.settlement in {"regional_lease", "spend_lease", "deferred_home"}:
        return "regional_lease"
    if authorization.settlement == "local" and typed_billing_store(STORE) is not None:
        return "local_typed"
    return "legacy"


def _gateway_evidence_disposition(authorization: GatewayAuthorization) -> str | None:
    outcome = str(authorization.finalization_outcome or "").strip().lower()
    if outcome in {"settled", "refunded"}:
        return "finalized"
    if outcome == "reaped_snapshot":
        return "reaped_snapshot"
    if authorization.settled:
        return "already_finalized"
    return None


def _intent_durable_gateway_data(
    authorization: Any, intent: SettleOutboxRow | None = None
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "authorization_id": authorization.id,
        "settled": False,
        "already_settled": False,
        "disposition": "intent_durable",
        "finalization_outcome": "pending",
    }
    if intent is not None:
        data.update(money_pair("cost", intent.actual_cost_micro))
        if intent.model_id:
            data["model"] = intent.model_id
        if intent.selected_usage_type:
            data["usage_type"] = intent.selected_usage_type
        endpoint = endpoint_for_id(intent.selected_endpoint_id)
        if endpoint is not None:
            data["provider"] = endpoint.provider
    return data


def _settle_body_with_safe_attribution(
    body: GatewaySettleRequest, authorization_id: str
) -> dict[str, Any]:
    settle_body = body.model_dump(exclude_none=True)
    settle_body.pop("tags", None)
    attribution_keys = (
        "user",
        "session_id",
        "trace",
        "app",
        "http_referer",
        "app_categories",
    )
    try:
        attribution = validate_request_attribution(
            user=body.user,
            session_id=body.session_id,
            trace=body.trace,
            app=body.app,
            http_referer=body.http_referer,
            app_categories=body.app_categories,
        )
    except InvalidAttribution as exc:
        for key in attribution_keys:
            settle_body.pop(key, None)
        logger.warning(
            "invalid gateway settlement attribution dropped authorization_id=%s error_class=%s",
            authorization_id,
            type(exc).__name__,
        )
        return settle_body
    for key in attribution_keys:
        settle_body.pop(key, None)
    settle_body.update(attribution.body_fields())
    return settle_body


def _settle_body_with_safe_client_context(
    settle_body: dict[str, Any], authorization_id: str
) -> dict[str, Any]:
    """Soft-validate the enclave's client telemetry; drop it rather than 4xx.

    Telemetry may never fail settlement. Anything that does not match the
    closed vocabulary in ``client_context`` is removed and logged; the money
    path continues unchanged.
    """
    if "client" in settle_body:
        client_context = parse_client_context(settle_body.get("client"))
        if client_context is None:
            settle_body.pop("client", None)
            logger.warning(
                "invalid gateway settlement client context dropped "
                "authorization_id=%s error_class=%s",
                authorization_id,
                "ValidationError",
            )
        else:
            settle_body["client"] = client_context.model_dump(exclude_none=True)

    if "gateway_request_id" in settle_body:
        gateway_request_id = parse_gateway_request_id(settle_body.get("gateway_request_id"))
        if gateway_request_id is None:
            settle_body.pop("gateway_request_id", None)
        else:
            settle_body["gateway_request_id"] = gateway_request_id
    return settle_body


def _settle_repair_metadata(settle_body: dict[str, Any]) -> dict[str, Any]:
    """Freeze only fields needed to reconstruct activity metadata.

    The durable outbox is an operational repair log, not a content store.
    Lenient request extras, trace dictionaries, and arbitrary metadata are
    deliberately excluded. The one metadata bit retained marks synthetic
    traffic so repaired rows stay out of public provider benchmarks.
    """
    frozen = {key: value for key, value in settle_body.items() if key in _SETTLE_REPAIR_FIELDS}
    if is_synthetic_metadata(settle_body.get("metadata")):
        frozen["metadata"] = {"trustedrouter_synthetic": "true"}
    return frozen


def _is_synthetic_settlement(
    body: GatewaySettleRequest,
    authorization: Any | None = None,
) -> bool:
    if authorization is not None and _authorization_is_synthetic(authorization):
        return True
    if body.app == "TrustedRouter Synthetic":
        return True
    return is_synthetic_metadata(body.metadata)


def _gateway_candidate_payload(
    model: Model,
    endpoint: ModelEndpoint,
    workspace_id: str,
    region: str,
    *,
    byok_configs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    usage_type = UsageType.for_endpoint(endpoint)
    byok_config = (
        _get_byok_provider(workspace_id, endpoint.provider, byok_configs) if usage_type.is_byok() else None
    )
    return {
        "endpoint_id": endpoint.id,
        "model": model.id,
        "upstream_model": endpoint.upstream_id or model.id,
        "provider": endpoint.provider,
        "provider_name": (PROVIDERS[endpoint.provider].name if endpoint.provider in PROVIDERS else endpoint.provider),
        "inference_location": inference_location_metadata(endpoint.provider, model.id),
        **_gateway_provider_route_payload(endpoint),
        "usage_type": usage_type.value,
        **_gateway_byok_payload(byok_config, workspace_id),
        "region": region,
    }

def _gateway_provider_route_payload(endpoint: ModelEndpoint) -> dict[str, Any]:
    """Return provider-specific, typed enforcement metadata for the enclave."""

    if endpoint.provider == "wafer" and endpoint_zero_data_retention(endpoint) is True:
        return {"wafer_zdr_required": True}
    return {}


def _gateway_byok_payload(byok_config: Any | None, workspace_id: str) -> dict[str, Any]:
    if byok_config is None:
        return {
            "byok_secret_ref": None,
            "byok_encrypted_secret": None,
            "byok_cache_key": None,
            "byok_key_hint": None,
            "byok_provider": None,
        }
    envelope_provider = str(byok_config.provider)
    return {
        # Older gateways resolve environment aliases. Never forward one,
        # even from a stored legacy row or a replayed authorization.
        "byok_secret_ref": (
            None if byok_config.secret_ref.strip().lower().startswith("env://") else byok_config.secret_ref
        ),
        "byok_encrypted_secret": encrypted_secret_payload(byok_config.encrypted_secret),
        "byok_cache_key": byok_cache_key(
            byok_config.encrypted_secret,
            workspace_id=workspace_id,
            provider=envelope_provider,
        ),
        "byok_key_hint": byok_config.key_hint,
        "byok_provider": envelope_provider,
    }


def _authorized_user_model_pair(
    authorization: Any,
) -> tuple[Model, ModelEndpoint] | None:
    """Rebuild a user-model sentinel only from authorization-frozen money facts.

    The live model is consulted solely for a display name. Its deletion,
    revision, prices, owner, endpoint, and secret material have no authority
    over settlement.
    """
    model_id = authorization.user_provided_model_id
    if not model_id:
        return None
    name = model_id
    try:
        live_model = STORE.get_user_model(model_id)
    except Exception:
        live_model = None
    if live_model is not None:
        name = live_model.name
    revision = authorization.user_provided_model_revision
    prompt_price = authorization.user_model_prompt_price_microdollars_per_m
    completion_price = authorization.user_model_completion_price_microdollars_per_m
    owner_user_id = authorization.user_model_owner_user_id
    if revision is None or prompt_price is None or completion_price is None or not owner_user_id:
        return None
    try:
        return user_model_gateway_pair(
            model_id=model_id,
            name=name,
            revision=int(revision),
            prompt_price_microdollars_per_m=int(prompt_price),
            completion_price_microdollars_per_m=int(completion_price),
            owner_user_id=owner_user_id,
            upstream_model_id=model_id,
        )
    except (TypeError, ValueError):
        return None


def _byok_configs_for_candidates(
    candidates: list[tuple[Model, ModelEndpoint]], workspace_id: str,
    *, folded_rows: dict[str, str] | None = None,
) -> dict[str, Any]:
    # Preserve alias preference in _get_byok_provider, deduplicate only the IO.
    providers = sorted({
        slug
        for _, endpoint in candidates
        if UsageType.for_endpoint(endpoint).is_byok()
        for slug in byok_storage_provider_candidates(endpoint.provider)
    })
    if folded_rows is not None:
        # Imported workspace ids can contain '#'. Match the COMPLETE entity id
        # before decoding so ws#other cannot contribute credentials to ws.
        # The range is complete: even a newly resolved slug has explicit absence.
        return {
            provider: decode_auth_record(raw, ByokProviderConfig) if raw is not None else None
            for provider in providers
            for raw in [folded_rows.get(f"{workspace_id}#{provider}")]
        }
    batch = getattr(STORE, "get_byok_providers", None)
    if callable(batch):
        return cast(dict[str, Any], batch(workspace_id, providers))
    return {provider: STORE.get_byok_provider(workspace_id, provider) for provider in providers}


def _byok_present_providers(
    candidates: list[tuple[Model, ModelEndpoint]],
    workspace_id: str,
    byok_configs: dict[str, Any] | None = None,
) -> frozenset[str]:
    """Providers of BYOK candidates whose credentials the workspace holds.

    One lookup per BYOK candidate, in candidate order, as admission has
    always made them; the pure pipeline keeps a BYOK candidate iff its
    provider is in this set.
    """
    present: set[str] = set()
    for _model, endpoint in candidates:
        usage_type = UsageType.for_endpoint(endpoint)
        if usage_type.is_byok() and _get_byok_provider(workspace_id, endpoint.provider, byok_configs) is not None:
            present.add(endpoint.provider)
    return frozenset(present)


def _get_byok_provider(
    workspace_id: str, provider: str, byok_configs: dict[str, Any] | None = None,
) -> Any | None:
    for storage_slug in byok_storage_provider_candidates(provider):
        config = (
            byok_configs[storage_slug]
            if byok_configs is not None and storage_slug in byok_configs
            else STORE.get_byok_provider(workspace_id, storage_slug)
        )
        if config is not None:
            return config
    return None


def _authorized_endpoint_ids(authorization: Any) -> set[str]:
    authorized_endpoint_ids: set[str] = set(authorization.candidate_endpoint_ids or ())
    if authorization.endpoint_id:
        authorized_endpoint_ids.add(authorization.endpoint_id)
    return authorized_endpoint_ids


def _select_authorized_endpoint(
    authorization: Any, body: GatewaySettleRequest
) -> ModelEndpoint | None:
    if authorization.model_id.startswith(featherless_on_demand.PREFIX):
        if (body.selected_model_id not in {None, authorization.model_id}
                or body.selected_endpoint_id not in {None, authorization.endpoint_id}):
            return None
        return featherless_on_demand.frozen(authorization, authorization.endpoint_id)
    user_model_pair = _authorized_user_model_pair(authorization)
    if user_model_pair is not None:
        frozen_model, frozen_endpoint = user_model_pair
        if body.selected_endpoint_id not in {None, frozen_endpoint.id}:
            return None
        # The enclave may echo the caller's raw spelling of the id
        # ("TrustedRouter/User-Foo", the short "user-foo" alias); authorize
        # normalized it before freezing, so compare normalized. A refused
        # settle here strands the hold, so be no stricter than the id grammar.
        selected_model_id = body.selected_model_id
        if (
            selected_model_id is not None
            and normalize_user_provided_model_id(selected_model_id) != frozen_model.id
        ):
            return None
        return frozen_endpoint
    authorized_endpoint_ids = authorization.candidate_endpoint_ids or []
    if not authorized_endpoint_ids and authorization.endpoint_id:
        authorized_endpoint_ids = [authorization.endpoint_id]
    selected_endpoint_id = body.selected_endpoint_id
    if selected_endpoint_id is not None:
        if selected_endpoint_id not in authorized_endpoint_ids:
            return None
        return _endpoint_for_id_compat(selected_endpoint_id)

    selected_model_id = body.selected_model_id or authorization.model_id
    if selected_model_id == authorization.model_id and authorization.endpoint_id:
        return _endpoint_for_id_compat(authorization.endpoint_id)

    for endpoint_id in authorized_endpoint_ids:
        endpoint = _endpoint_for_id_compat(endpoint_id)
        if endpoint is not None and endpoint.model_id == selected_model_id:
            return endpoint

    authorized_model_ids = authorization.candidate_model_ids or [authorization.model_id]
    if selected_model_id not in authorized_model_ids:
        return None
    model = MODELS.get(selected_model_id)
    return default_endpoint_for_model(model) if model is not None else None


def _marked_endpoint_id(authorization: GatewayAuthorization, body: GatewaySettleRequest) -> str | None:
    """The endpoint that a marked row's settle is at, of those the row froze, as
    _select_authorized_endpoint chooses, but never by what today's catalog lists:
    a retry after a deploy must cost what the first try did. None when the row did
    not authorize the one that the body names."""
    endpoint_ids = authorization.candidate_endpoint_ids
    model_id = body.selected_model_id or authorization.model_id
    if body.selected_endpoint_id is not None:
        return body.selected_endpoint_id if body.selected_endpoint_id in endpoint_ids else None
    # The row's own is the first.
    return next((each for each in endpoint_ids if each.rpartition("@")[0] == model_id), None)


def _marked_settlement_endpoint(authorization: GatewayAuthorization, endpoint_id: str) -> ModelEndpoint | None:
    """The endpoint of a marked row's settle. One that the catalog no longer has at
    all is made from its id, and has no price: the row has that. One that takes no
    new requests is not taken against a heartbeat that names another, while the row
    is open; for a second-marked open row (settle,hb) heartbeats live in the lease,
    so the caller sends the retired endpoint to the owner to check against its
    hold's heartbeats instead of taking it as found here. None has to have named
    it: a gateway's stream is heartbeated from before its head, at the endpoint
    that its settle names, so a heartbeat still on its way names no other, and a
    settle that waited for one could wait for good. What a row ended with costs
    nothing at any endpoint."""
    listed = endpoint_for_id(endpoint_id)
    if listed is not None:
        return listed
    recorded = authorization.selected_endpoint_id
    if not authorization.settled and recorded not in {None, endpoint_id}:
        return None
    kept = _endpoint_for_id_compat(endpoint_id)
    if kept is not None:
        return kept
    named = endpoint_provider_and_model(endpoint_id)
    if named is None:
        return None
    return ModelEndpoint(
        id=endpoint_id, model_id=named[1], provider=named[0],
        # A lease admits a request to prepaid endpoints alone.
        usage_type=UsageType.CREDITS.value,
    )


# The reason= of the designed 503 a settle or refund answers when its
# authorized endpoint is missing from this process's catalog.
SETTLE_ENDPOINT_NOT_IN_THIS_CATALOG: UnavailableReason = "endpoint_not_in_this_catalog"


def _authorized_endpoint_missing_here(
    authorization: Any, body: GatewaySettleRequest
) -> str | None:
    """Called only after _select_authorized_endpoint returned None: what it
    found authorized but could not resolve in this process's catalog (the
    endpoint id, or the model when no authorized endpoint names it), or None
    when its None meant the selection itself was not authorized.

    The catalog is built when the process starts, from the provider manifests
    of its own release, so two revisions serving one rollout can disagree
    about which routes exist. The authorization is the authority on what was
    authorized; the local catalog only says whether this revision can price
    it."""
    if _authorized_user_model_pair(authorization) is not None:
        return None
    # Each branch below is the selector's, with its authorization test kept
    # and its catalog lookup asked only whether this process can resolve.
    authorized_endpoint_ids = authorization.candidate_endpoint_ids or []
    if not authorized_endpoint_ids and authorization.endpoint_id:
        authorized_endpoint_ids = [authorization.endpoint_id]
    selected_endpoint_id = body.selected_endpoint_id
    if selected_endpoint_id is not None:
        if selected_endpoint_id not in authorized_endpoint_ids:
            return None
        return _unresolved_here(selected_endpoint_id)

    selected_model_id = body.selected_model_id or authorization.model_id
    if selected_model_id == authorization.model_id and authorization.endpoint_id:
        return _unresolved_here(authorization.endpoint_id)

    # The selector then takes a candidate endpoint serving the model, else
    # the model's default endpoint when the model is authorized. Authorize
    # records each candidate's model beside it (the two lists are parallel),
    # so a candidate this catalog lacks is still known to serve its model. A
    # row without that list is read through endpoint_provider_and_model: the
    # catalog's model while it lists the endpoint, else the id's own
    # "<model>@<provider>/<tier>", split at the last "@" (a model id may
    # carry one).
    candidate_endpoint_ids = authorization.candidate_endpoint_ids or []
    candidate_model_ids = authorization.candidate_model_ids or []
    models_served = (
        candidate_model_ids
        if len(candidate_model_ids) == len(candidate_endpoint_ids)
        else [
            (named[1] if (named := endpoint_provider_and_model(endpoint_id)) is not None else None)
            for endpoint_id in candidate_endpoint_ids
        ]
    )
    serving = [
        endpoint_id
        for endpoint_id, model_id in zip(candidate_endpoint_ids, models_served, strict=True)
        if model_id == selected_model_id
    ]
    authorized_model_ids = candidate_model_ids or [authorization.model_id]
    if not serving and selected_model_id not in authorized_model_ids:
        return None
    missing = [endpoint_id for endpoint_id in serving if _endpoint_for_id_compat(endpoint_id) is None]
    return str(missing[0]) if missing else f"{selected_model_id} (default endpoint)"


def _held_settlement_endpoint(
    authorization: Any, body: GatewaySettleRequest, missing_here: str | None, *, success: bool
) -> ModelEndpoint | None:
    """The held route that can finish this request, given the endpoint
    _authorized_endpoint_missing_here found authorized but absent.

    A refund charges nothing, so the route is enough. A settlement must name
    the endpoint that served it, since the primary route the authorization
    implies may not be the one. A heartbeat must have recorded that endpoint,
    unless it is the only one authorized: the first heartbeat can commit after
    this read, and the endpoint it records never changes. A settlement also
    needs prices frozen at authorization: the refresh can reprice a held row,
    so its own tariff is not evidence of what was authorized. Priority is priced from
    the catalog even with a snapshot. Without frozen prices the settlement
    stays retryable, for a revision that still serves the route.

    _endpoint_for_id_compat leaves these routes out because an idempotent
    authorize replay also reads it, and a replay must not offer a held route."""
    from trusted_router.catalog_registry import HELD_CHAT_SETTLEMENT_ROUTES

    if missing_here is None or (held := HELD_CHAT_SETTLEMENT_ROUTES.get(missing_here)) is None:
        return None
    endpoint, recorded = held[1], authorization.selected_endpoint_id
    if success and (
        body.selected_endpoint_id != endpoint.id
        or (recorded is None and _authorized_endpoint_ids(authorization) != {endpoint.id})
        or recorded not in {None, endpoint.id}
        or billing_pricing_snapshot(authorization) is None
        or openai_priority_applies(
            endpoint, _actual_service_tier_or_error(body.service_tier), at=authorization.created_at
        )
    ):
        return None
    return endpoint


def _unresolved_here(endpoint_id: str) -> str | None:
    return None if _endpoint_for_id_compat(endpoint_id) is not None else str(endpoint_id)


_PRE_RENAME_ERGO_ENDPOINTS = {
    f"amazon-fmr/ergo@{suffix}": f"amazon/ergo@{suffix}"
    for suffix in ("chutes/prepaid", "chutes/byok", "io-net/prepaid")
}


def _model_for_authorized_endpoint(endpoint: ModelEndpoint) -> Model | None:
    if endpoint.id == design_billing.ENDPOINT:
        from trusted_router.catalog_registry import JUICE_MODEL

        return JUICE_MODEL
    # Keep the original receipt identity on an existing hold, without adding
    # the old model to the catalog or minting new holds under retired IDs.
    if endpoint.id in _PRE_RENAME_ERGO_ENDPOINTS and (model := MODELS.get("amazon/ergo")):
        return replace(model, id=endpoint.model_id)
    if endpoint.model_id.startswith("featherless/"):
        return featherless_on_demand.as_model(endpoint)
    model = MODELS.get(endpoint.model_id)
    if model is None:
        from trusted_router.catalog_registry import (
            DELISTED_CHAT_SETTLEMENT_ROUTES,
            HELD_CHAT_SETTLEMENT_ROUTES,
        )

        for routes in (DELISTED_CHAT_SETTLEMENT_ROUTES, HELD_CHAT_SETTLEMENT_ROUTES):
            archived = routes.get(endpoint.id)
            if archived is not None and archived[1] is endpoint:
                return archived[0]
    return model


def _endpoint_for_id_compat(endpoint_id: str) -> ModelEndpoint | None:
    endpoint = endpoint_for_id(endpoint_id)
    if endpoint is not None:
        return endpoint

    # This helper is settlement-only, after the authorization's endpoint IDs
    # have been checked. A hold must not strand pre-hold charges or refunds.
    from trusted_router.catalog_registry import (
        CLOSED_WEIGHT_SETTLEMENT_ENDPOINTS,
        DELISTED_CHAT_SETTLEMENT_ROUTES,
        HELD_PREPAID_SETTLEMENT_ENDPOINTS,
        JUICE_ENDPOINT,
    )

    if endpoint_id == JUICE_ENDPOINT.id:
        return JUICE_ENDPOINT

    held_endpoint = HELD_PREPAID_SETTLEMENT_ENDPOINTS.get(
        endpoint_id
    ) or CLOSED_WEIGHT_SETTLEMENT_ENDPOINTS.get(endpoint_id)
    if held_endpoint is not None:
        return held_endpoint

    if archived := DELISTED_CHAT_SETTLEMENT_ROUTES.get(endpoint_id):
        return archived[1]

    if canonical := _PRE_RENAME_ERGO_ENDPOINTS.get(endpoint_id):
        route = endpoint_for_id(canonical)
        return replace(route, id=endpoint_id, model_id="amazon-fmr/ergo") if route is not None else None

    model_id, separator, usage_suffix = endpoint_id.partition("@gemini/")
    if not separator or usage_suffix not in {"prepaid", "byok"}:
        return None
    model = MODELS.get(model_id)
    if model is None:
        return None

    # Before the split, prepaid chat used Vertex while Gemini embeddings and
    # BYOK used AI Studio. Preserve that exact route when an authorization
    # created by the old control plane settles or replays after deployment.
    provider = (
        "google-ai-studio"
        if usage_suffix == "byok" or model.supports_embeddings
        else "google-vertex"
    )
    return endpoint_for_id(f"{model_id}@{provider}/{usage_suffix}")


# Providers name the ordinary, non-expedited tier differently. Anthropic
# reports usage.service_tier="standard"; OpenAI reports "default". They mean
# the same thing and price the same, so both settle as "default".
#
# Deliberately NOT aliased: Anthropic "batch" and OpenAI "flex"/"scale" are
# cheaper tiers, and quietly settling one of those as "default" would overcharge
# the customer. An unrecognized tier still fails loudly rather than mis-pricing.
_SERVICE_TIER_SYNONYMS = {"standard": "default"}


def _actual_service_tier_or_error(service_tier: str | None) -> str | None:
    if service_tier is None:
        return None
    normalized = service_tier.strip().lower()
    normalized = _SERVICE_TIER_SYNONYMS.get(normalized, normalized)
    if normalized not in {"default", "priority"}:
        raise api_error(
            400,
            "settlement service_tier must be the actual default or priority tier",
            ErrorType.BAD_REQUEST,
        )
    return normalized


def _is_native_batch_route(route_type: str | None) -> bool:
    return (route_type or "").strip().lower().startswith(_NATIVE_BATCH_ROUTE_PREFIX)


def _native_batch_eligibility(
    *,
    route_type: str | None,
    retention_allowed: bool,
    model_usage_type: UsageType,
    custom_model: Any | None,
    broadcast_destinations: list[dict[str, Any]],
    requested_model_id: str,
    endpoint: ModelEndpoint,
) -> bool:
    """Freeze the provider-retention and discount decision at authorization."""
    return (
        _is_native_batch_route(route_type)
        and retention_allowed
        and model_usage_type == UsageType.CREDITS
        and custom_model is None
        and not broadcast_destinations
        and not names_router_model(requested_model_id)
        and endpoint.provider.strip().lower() in _NATIVE_BATCH_BILLED_FRACTION_BPS
    )


def _native_batch_request_allows_retention(body: dict[str, Any], settings: Settings) -> bool:
    """Fail closed on privacy/routing metadata visible to the control plane.

    Provider-native Batch APIs temporarily retain request and result content.
    The measured enclave separately validates the complete request body with a
    strict field allowlist before exporting content. This second gate covers
    the non-content routing state the control plane can independently verify.
    """
    if body.get("models"):
        return False
    if ":" in str(body.get("model") or ""):
        # Native Batch retention is an opt-in contract. Keep every shorthand
        # model variant on the managed path until that suffix is explicitly
        # audited, even when today's suffix changes only price or throughput.
        return False
    if body.get("service_tier"):
        return False
    if any(
        key in body
        for key in {
            "zdr",
            "e2e",
            "confidential",
            "data_collection",
            "min_privacy",
            "jurisdiction",
            "store",
        }
    ):
        return False
    provider = body.get("provider")
    if provider is not None and (
        not isinstance(provider, dict)
        or any(key not in _NATIVE_BATCH_PROVIDER_FIELDS for key in provider)
    ):
        return False
    provider = provider or {}
    if (
        str(provider.get("data_collection") or "").strip().lower() == "deny"
        or bool(str(provider.get("min_privacy") or "").strip())
        or bool(str(provider.get("jurisdiction") or "").strip())
        or str(provider.get("usage") or "").strip().lower() == "byok"
    ):
        return False
    preferences = resolved_route_preferences(body, settings)
    return not (
        preferences.data_collection == "deny"
        or preferences.min_privacy_rank > 0
        or preferences.provider_jurisdiction is not None
        or preferences.usage_type == "BYOK"
    )


def _is_native_batch_idempotency_key(idempotency_key: str | None) -> bool:
    return (idempotency_key or "").startswith(NATIVE_BATCH_IDEMPOTENCY_PREFIX)


def _require_native_batch_route_binding(
    route_type: str | None,
    idempotency_key: str | None,
) -> None:
    if _is_native_batch_route(route_type) != _is_native_batch_idempotency_key(idempotency_key):
        raise api_error(
            400,
            "native Batch route must use its enclave-generated idempotency key",
            ErrorType.BAD_REQUEST,
        )


def _authorization_ttl_seconds(route_type: str | None) -> int:
    return 26 * 60 * 60 if _is_native_batch_route(route_type) else GATEWAY_RESERVATION_TTL_SECONDS


def _native_batch_cost_or_error(
    cost_microdollars: int,
    *,
    route_type: str | None,
    provider: str,
    idempotency_key: str | None = None,
    native_batch_eligible: bool = False,
    selected_usage_type: UsageType = UsageType.CREDITS,
) -> int:
    if not _is_native_batch_route(route_type):
        if _is_native_batch_idempotency_key(idempotency_key):
            raise api_error(
                400,
                "native Batch authorization requires native Batch settlement",
                ErrorType.BAD_REQUEST,
            )
        return cost_microdollars
    _require_native_batch_route_binding(route_type, idempotency_key)
    if not native_batch_eligible:
        raise api_error(
            400,
            "authorization is not eligible for native Batch settlement",
            ErrorType.BAD_REQUEST,
        )
    if selected_usage_type != UsageType.CREDITS:
        raise api_error(
            400,
            "native Batch settlement requires a prepaid provider route",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    billed_fraction_bps = _NATIVE_BATCH_BILLED_FRACTION_BPS.get(provider.strip().lower())
    if billed_fraction_bps is None:
        raise api_error(
            400,
            "selected provider does not support TrustedRouter native Batch settlement",
            ErrorType.MODEL_NOT_SUPPORTED,
        )
    if cost_microdollars <= 0:
        return 0
    # Round upward so a positive billable request never disappears below the
    # integer microdollar ledger's minimum unit.
    return max(1, (cost_microdollars * billed_fraction_bps + 9_999) // 10_000)


def _provider_price_tier_input_tokens(
    endpoint: ModelEndpoint,
    reported_input_tokens: int | None,
) -> int | None:
    """Admit a provider-private tier basis only for its pinned model contract.

    The predicate is shared with authorize's async-v1 eligibility
    (services/async_settle.py), which leaves such an endpoint to this path.
    """

    if provider_model_has_private_price_tier_basis(endpoint.provider, endpoint.model_id):
        return reported_input_tokens
    return None


def _partner_billing_mode_or_error(
    *,
    requested_model_id: str | None,
    route_type: str | None,
    idempotency_key: str | None,
) -> PartnerBillingMode | None:
    try:
        return partner_billing_mode(
            requested_model_id=requested_model_id,
            route_type=route_type,
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        raise api_error(400, str(exc), ErrorType.BAD_REQUEST) from exc


def _schedule_auto_refill(
    workspace_id: str,
    authorization_id: str,
    settings: Settings,
    background_tasks: BackgroundTasks | None,
) -> None:
    from trusted_router.services.auto_refill import (
        maybe_charge_after_settle,
        settlement_auto_refill_idempotency_key,
    )

    # The internal surface has no Stripe credential. Its successful credit
    # settlement attached durable refill work to the settlement outbox row;
    # the control-owned drain performs the charge. Combined preserves the
    # legacy in-process behavior below.
    if settings.service_surface == "internal":
        return
    idempotency_key = settlement_auto_refill_idempotency_key(authorization_id)
    if background_tasks is not None:
        background_tasks.add_task(
            maybe_charge_after_settle,
            workspace_id,
            settings=settings,
            idempotency_key=idempotency_key,
        )
        return
    maybe_charge_after_settle(
        workspace_id,
        settings=settings,
        idempotency_key=idempotency_key,
    )
