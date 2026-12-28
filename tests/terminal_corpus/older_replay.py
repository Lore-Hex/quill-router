"""Measured replay support for the older settle/refund wire corpus.

Runs concrete JSON-validated `GatewaySettleRequest` cases through the real
`_settle_gateway_authorization` handler with isolated in-memory storage,
recording typed finalization, suppressed external side effects, and selective
`sys.monitoring` line tracing.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import datetime as dt
import enum
import hashlib
import inspect
import json
import math
import re
import sys
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import CodeType
from typing import Any, Literal, cast

from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError

from tests.terminal_corpus import older
from trusted_router import (
    design_billing,
    design_jobs,
    stage_d,
    storage,
    storage_design_jobs,
    video_billing,
)
from trusted_router.catalog import MODEL_ENDPOINTS, ModelEndpoint
from trusted_router.catalog_registry import JUICE_ENDPOINT
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.routing_state import RoutingState
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.services import shape_counts
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_models import (
    GatewayAuthorization,
    Generation,
    ProviderBenchmarkSample,
    SettleOutboxRow,
    TypedFinalizeResult,
    UserModelPayout,
)
from trusted_router.store_protocol import Store, TypedBillingStore
from trusted_router.types import UsageType
from trusted_router.web_fetch import (
    FETCH_PRICE_MICRODOLLARS,
    FETCH_UPSTREAM_COST_MICRODOLLARS,
)

DEFAULT_WORKSPACE_ID = "ws-corpus-replay"
DEFAULT_KEY_HASH = "kh-corpus-replay"
DEFAULT_REGION = "us-central1"
DEFAULT_CREATED_AT = "2026-12-10T00:00:00+00:00"
DEFAULT_HOLD_MICRODOLLARS = 1_000_000_000_000
DEFAULT_HOLD_BOUNDARY_BASE_MICRODOLLARS = 33_760
DEFAULT_VIDEO_OUTPUT_TOKEN_LIMIT = 100_000
DEFAULT_USER_MODEL_ID = "trustedrouter/corpus-user-model"
DEFAULT_USER_MODEL_OWNER_ID = "usr-corpus-owner"
DEFAULT_USER_MODEL_PROMPT_PRICE = 1_000_000
DEFAULT_USER_MODEL_COMPLETION_PRICE = 2_000_000
DEFAULT_PRIMARY_ENDPOINT_ID = "openai/gpt-5.6-luna@openai/prepaid"
DEFAULT_SECONDARY_ENDPOINT_ID = "openai/gpt-5.6-terra@openai/prepaid"
DEFAULT_PRIMARY_BYOK_ENDPOINT_ID = "openai/gpt-5.6-luna@openai/byok"
DEFAULT_SECONDARY_BYOK_ENDPOINT_ID = "openai/gpt-5.6-terra@openai/byok"
VIDEO_METERED_ENDPOINT_ID = "bytedance/seedance-2.0@byteplus/prepaid"
VIDEO_FIXED_ENDPOINT_ID = "runway/gen-4.5@runway/prepaid"
DEFAULT_DESIGN_PROMPT_TOKENS = 100
DEFAULT_DESIGN_COMPLETION_TOKENS = 50
DEFAULT_DESIGN_COST_MICRODOLLARS = (
    DEFAULT_DESIGN_PROMPT_TOKENS * design_billing.JUICE_V1.prompt_microdollars
    + DEFAULT_DESIGN_COMPLETION_TOKENS * design_billing.JUICE_V1.completion_microdollars
    + design_billing.JUICE_V1.image_microdollars
)

OutcomeKind = Literal[
    "finalized_settle",
    "finalized_refund",
    "already_finalized",
    "leased_handoff",
    "http_refusal",
    "expected_exception",
]

GOLDEN_PATH = Path(__file__).resolve().parent / "older_golden.json"
DIGEST_HEX_LEN = 16
GOLDEN_DIGESTS_PER_LINE = 2048

# Fields proven nondeterministic by running full-corpus replay in two separate
# processes with different PYTHONHASHSEED values and diffing canonical records.
NONDETERMINISTIC_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("SettleOutboxRow", "created_at", "Wall-clock iso_now() default assigned when constructing SettleOutboxRow."),
    ("SettleOutboxRow", "next_attempt_at", "Wall-clock iso_now() default assigned when constructing SettleOutboxRow."),
    ("ProviderBenchmarkSample", "id", "Random uuid4 bench-<hex> id assigned in ProviderBenchmarkSample.from_provider_error."),
    ("ProviderBenchmarkSample", "created_at", "Wall-clock iso_now() default assigned when constructing ProviderBenchmarkSample."),
)
_NONDET_FIELD_KEYS = frozenset((dc, f) for dc, f, _ in NONDETERMINISTIC_FIELDS)
_JSON_STRING_FIELDS = frozenset({"settle_body", "pricing_snapshot", "video_pricing_snapshot"})
_ISO_NOW_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_BENCH_UUID4_RE = re.compile(r"bench-([0-9a-f]{32})")

_SIG_GET_GATEWAY_AUTH = inspect.signature(SpannerStore.get_gateway_authorization)
_SIG_GET_USER_MODEL = inspect.signature(SpannerStore.get_user_model)
_SIG_DESIGN_PURCHASES = inspect.signature(SpannerStore.design_purchases)
_SIG_DESIGN_PURCHASES_GET = inspect.signature(storage_design_jobs.memory_design_jobs().get)
_SIG_ONE_COMMIT = inspect.signature(SpannerStore.typed_settle_one_commit_result)
_SIG_ROUTING_OBSERVE = inspect.signature(RoutingState.observe)
_SIG_ROUTING_REMEMBER = inspect.signature(RoutingState.remember)
_SIG_ROUTING_RELEASE_FUNDING = inspect.signature(RoutingState.release_provider_funding)
_SIG_ROUTING_HOLD_FUNDING = inspect.signature(RoutingState.hold_provider_funding)
_SIG_LEASED_SETTLE = inspect.signature(gateway._settle_leased_authorization)
_SUPPRESSED_GATEWAY_HELPERS: tuple[tuple[str, inspect.Signature, Any], ...] = (
    ("_schedule_auto_refill", inspect.signature(gateway._schedule_auto_refill), None),
    (
        "_schedule_successful_settle_followups",
        inspect.signature(gateway._schedule_successful_settle_followups),
        None,
    ),
    ("enqueue_metadata_broadcast", inspect.signature(gateway.enqueue_metadata_broadcast), None),
    ("drain_broadcast_queue", inspect.signature(gateway.drain_broadcast_queue), 0),
    ("should_drain_inline", inspect.signature(gateway.should_drain_inline), False),
    ("release_user_model_slot", inspect.signature(gateway.release_user_model_slot), None),
    (
        "record_user_model_gateway_result",
        inspect.signature(gateway.record_user_model_gateway_result),
        None,
    ),
)


def is_recent_iso_now(
    value: Any, *, window_start: dt.datetime, window_end: dt.datetime
) -> bool:
    """Return True iff `value` is a UTC iso_now() timestamp inside `[window_start, window_end]`."""
    if type(value) is not str or _ISO_NOW_RE.fullmatch(value) is None:
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return window_start <= parsed <= window_end


def is_bench_uuid4(value: Any) -> bool:
    """Return True iff `value` is a `bench-<32 lowercase hex>` UUID version 4 string."""
    if type(value) is not str:
        return False
    match = _BENCH_UUID4_RE.fullmatch(value)
    if match is None:
        return False
    return uuid.UUID(match.group(1)).version == 4


def _normalize_nondet_field(
    dc_name: str, field_name: str, value: Any, *,
    window_start: dt.datetime | None, window_end: dt.datetime | None,
) -> Any:
    if (dc_name, field_name) == ("ProviderBenchmarkSample", "id"):
        if not is_bench_uuid4(value):
            raise ValueError(f"invalid nondeterministic {dc_name}.{field_name}: {value!r}")
        return "<nondeterministic:bench_uuid4>"
    if field_name in ("created_at", "next_attempt_at") and window_start is not None and window_end is not None:
        if not is_recent_iso_now(value, window_start=window_start, window_end=window_end):
            raise ValueError(
                f"invalid nondeterministic {dc_name}.{field_name}: {value!r} "
                f"(expected UTC iso_now in [{window_start.isoformat()}, {window_end.isoformat()}])"
            )
        return "<nondeterministic:iso_now>"
    raise AssertionError(f"no normalizer configured for {(dc_name, field_name)!r}")


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key in canonical record: {key!r}")
        out[key] = val
    return out


def _normalize_http_headers(headers: Mapping[Any, Any] | None) -> tuple[tuple[str, str], ...]:
    if not headers:
        return ()
    pairs: list[tuple[str, str]] = []
    for k, v in headers.items():
        if type(k) is not str or type(v) is not str:
            raise TypeError(
                f"non-string HTTP header in canonical record: "
                f"{type(k).__qualname__}={k!r}: {type(v).__qualname__}={v!r}"
            )
        pairs.append((k, v))
    return tuple(sorted(pairs))


def canonicalize_value(
    value: Any, *, field_name: str | None = None, replay_settings: Settings | None = None,
    replay_settings_snapshot: Settings | None = None,
    replay_store: Any = None, replay_background_tasks: Any = None,
    window_start: dt.datetime | None = None,
    window_end: dt.datetime | None = None, normalize: bool = True,
) -> Any:
    """Deep-copy and canonicalize a value at call time, preserving int vs float and types."""
    none_type = type(None)
    json_fields, nondet_keys = _JSON_STRING_FIELDS, _NONDET_FIELD_KEYS

    def _walk(val: Any, fname: str | None = None) -> Any:
        t = type(val)
        if t is none_type or t is int or t is bool:
            return val
        if t is str:
            if fname is not None and fname in json_fields:
                try:
                    parsed = json.loads(val, object_pairs_hook=_reject_duplicate_json_keys)
                except json.JSONDecodeError:
                    return {"__raw_str__": val}
                return {"__json__": _walk(parsed)}
            return val
        if t is float:
            return val if math.isfinite(val) else {"__float__": str(val)}
        if isinstance(val, enum.Enum):
            return {"__enum__": t.__name__, "value": val.value}
        if t is dict:
            out: dict[str, Any] = {}
            for k, v in val.items():
                if type(k) is not str:
                    raise TypeError(f"non-string dict key in canonical record: {type(k).__qualname__}")
                out[k] = _walk(v, k)
            return out
        if t is list:
            return [_walk(item) for item in val]
        if t is tuple:
            return {"__tuple__": [_walk(item) for item in val]}
        if dataclasses.is_dataclass(val) and not isinstance(val, type):
            dc_name = t.__name__
            raw = dataclasses.asdict(val)
            extra = getattr(val, "__dict__", None)
            if extra is not None and len(extra) != len(raw):
                for k, v in extra.items():
                    if k not in raw:
                        raw[k] = copy.deepcopy(v)
            fields = {
                k: _walk(
                    _normalize_nondet_field(dc_name, k, v, window_start=window_start, window_end=window_end)
                    if normalize and (dc_name, k) in nondet_keys else v,
                    k,
                )
                for k, v in raw.items()
            }
            return {"__dataclass__": dc_name, "fields": fields}
        if isinstance(val, Settings):
            if replay_settings_snapshot is not None and val != replay_settings_snapshot:
                if replay_settings is not None and val is replay_settings:
                    raise AssertionError("handler mutated settings object in place during call")
                raise AssertionError("handler passed modified settings object during call")
            summary: dict[str, Any] = {
                "environment": val.environment, "service_surface": val.service_surface,
                "settle_outbox_enabled": val.settle_outbox_enabled, "async_settle_enabled": val.async_settle_enabled,
                "broadcast_inline_drain_enabled": val.broadcast_inline_drain_enabled,
            }
            if replay_settings is not None and val is not replay_settings:
                summary["not_replay_settings"] = True
            return {"__settings__": summary}
        if replay_store is not None and val is replay_store:
            return {"__ref__": "replay_store"}
        if replay_background_tasks is not None and val is replay_background_tasks:
            return {"__ref__": "replay_background_tasks"}
        if t in (set, frozenset):
            items = [_walk(item) for item in val]
            return {"__set__": sorted(items, key=lambda x: json.dumps(x, sort_keys=True, separators=(",", ":")))}
        raise TypeError(f"unsupported value in canonical replay record: {t.__qualname__}")

    return _walk(value, field_name)


def digest_canonical_record(record: Any) -> str:
    """Return the first 16 lowercase hex chars of sha256 over canonical JSON."""
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:DIGEST_HEX_LEN]


def compute_total_digest(digests: Iterable[str]) -> str:
    """Return the full sha256 hex digest over all per-observation digests in order."""
    return hashlib.sha256("".join(digests).encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class GoldenDigest:
    """Committed golden digest table for the older-wire corpus replay."""

    count: int
    outcome_counts: dict[str, int]
    total_digest: str
    digests: tuple[str, ...]


def load_golden(path: Path | None = None) -> GoldenDigest:
    """Load the committed golden digest JSON file."""
    target = GOLDEN_PATH if path is None else path
    raw = json.loads(target.read_text(encoding="utf-8"))
    hex_len = int(raw["digest_hex_len"])
    assert hex_len == DIGEST_HEX_LEN, hex_len
    joined = "".join(raw["digests"])
    count = int(raw["count"])
    assert len(joined) == count * hex_len, (len(joined), count * hex_len)
    digests = tuple(joined[i : i + hex_len] for i in range(0, len(joined), hex_len))
    return GoldenDigest(
        count=count,
        outcome_counts={str(k): int(v) for k, v in raw["outcome_counts"].items()},
        total_digest=str(raw["total_digest"]),
        digests=digests,
    )


def write_golden(bundle: ReplayBundle, path: Path | None = None) -> dict[str, Any]:
    """Write the golden digest JSON file from a full-corpus `ReplayBundle`."""
    target = GOLDEN_PATH if path is None else path
    digests = [obs.digest for obs in bundle.observations]
    chunks = [
        "".join(digests[i : i + GOLDEN_DIGESTS_PER_LINE])
        for i in range(0, len(digests), GOLDEN_DIGESTS_PER_LINE)
    ]
    counts = Counter(obs.outcome_kind for obs in bundle.observations)
    payload: dict[str, Any] = {
        "version": 1,
        "digest_hex_len": DIGEST_HEX_LEN,
        "count": len(digests),
        "outcome_counts": {k: counts[k] for k in sorted(counts)},
        "total_digest": bundle.total_digest,
        "digests": chunks,
    }
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def _bind_production_call(
    sig: inspect.Signature,
    *,
    has_self: bool,
    self_obj: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    bound = sig.bind(self_obj, *args, **kwargs) if has_self else sig.bind(*args, **kwargs)
    bound.apply_defaults()
    bound_args = dict(bound.arguments)
    if has_self:
        bound_args.pop("self", None)
    return bound_args


class UnexpectedStorageCallError(AssertionError):
    """Raised when the handler calls an unpermitted storage method during replay."""


@dataclass(frozen=True, slots=True)
class RoutingObservation:
    """One recorded `ROUTING_STATE.observe` call."""

    endpoint_id: str
    region: str
    latency: float
    throughput: float


@dataclass(frozen=True, slots=True)
class GenerationRecord:
    """Immutable snapshot of behavioral fields from a `Generation`."""

    id: str
    request_id: str
    workspace_id: str
    key_hash: str
    model: str
    provider: str | None
    usage_type: Any
    tokens_prompt: int
    tokens_completion: int
    cached_input_tokens: int
    total_cost_microdollars: int
    operator_cost_microdollars: int | None
    speed_tokens_per_second: float
    elapsed_milliseconds: int | None
    first_token_milliseconds: int | None
    app: str
    user: str | None
    http_referer: str | None
    app_categories: tuple[str, ...]
    gateway_request_id: str | None
    client_source: str | None
    client_sdk: str | None
    client_attempt: int | None
    tags: tuple[tuple[str, str], ...]

    @classmethod
    def from_generation(cls, gen: Generation) -> GenerationRecord:
        return cls(
            id=gen.id, request_id=gen.request_id, workspace_id=gen.workspace_id,
            key_hash=gen.key_hash,
            model=gen.model, provider=gen.provider, usage_type=gen.usage_type,
            tokens_prompt=gen.tokens_prompt, tokens_completion=gen.tokens_completion,
            cached_input_tokens=gen.cached_input_tokens,
            total_cost_microdollars=gen.total_cost_microdollars,
            operator_cost_microdollars=gen.operator_cost_microdollars,
            speed_tokens_per_second=gen.speed_tokens_per_second,
            elapsed_milliseconds=gen.elapsed_milliseconds,
            first_token_milliseconds=gen.first_token_milliseconds,
            app=gen.app, user=gen.user, http_referer=gen.http_referer,
            app_categories=tuple(gen.app_categories), gateway_request_id=gen.gateway_request_id,
            client_source=gen.client_source, client_sdk=gen.client_sdk,
            client_attempt=gen.client_attempt, tags=tuple(sorted(gen.tags.items())),
        )


@dataclass(frozen=True, slots=True)
class BenchmarkRecord:
    """Immutable snapshot of a refund `ProviderBenchmarkSample`."""

    id: str
    model: str
    provider: str
    workspace_id: str
    usage_type: Any
    streamed: bool
    input_tokens: int
    total_cost_microdollars: int
    elapsed_milliseconds: int | None
    error_status: int | None
    error_type: str | None

    @classmethod
    def from_sample(cls, sample: ProviderBenchmarkSample) -> BenchmarkRecord:
        return cls(
            id=sample.id, model=sample.model, provider=sample.provider,
            workspace_id=sample.workspace_id, usage_type=sample.usage_type,
            streamed=sample.streamed, input_tokens=sample.input_tokens,
            total_cost_microdollars=sample.total_cost_microdollars,
            elapsed_milliseconds=sample.elapsed_milliseconds,
            error_status=sample.error_status, error_type=sample.error_type,
        )


@dataclass(frozen=True, slots=True)
class FinalizationRecord:
    """Immutable record of one `typed_settle_one_commit_result` call."""

    authorization_id: str
    success: Any
    selected_usage_type: Any
    actual_microdollars: Any
    intent_authorization_id: Any
    intent_actual_cost_micro: Any
    intent_reservation_id: str | None
    intent_selected_endpoint_id: str | None
    intent_model_id: str | None
    intent_selected_usage_type: Any
    intent_auto_refill_workspace_id: str | None
    intent_settle_body_json: str
    generation: GenerationRecord | None
    user_model_payout_present: bool
    user_model_payout_amount: int | None
    user_model_payout_owner: str | None
    user_model_payout_model: str | None
    user_model_payout_payer_workspace_id: str | None
    app_markup_payout_present: bool
    custom_model_markup_payout_present: bool
    refund_benchmark: BenchmarkRecord | None


@dataclass(frozen=True, slots=True)
class LeasedHandoffRecord:
    """Immutable record of one `_settle_leased_authorization` handoff."""

    authorization_id: str
    success: Any
    selected_usage_type: Any
    actual_cost: Any
    intent_authorization_id: Any
    intent_actual_cost_micro: Any
    intent_selected_endpoint_id: str | None
    intent_model_id: str | None
    intent_selected_usage_type: Any
    generation: GenerationRecord | None
    refund_benchmark: BenchmarkRecord | None


@dataclass(frozen=True, slots=True)
class BuiltFixture:
    """Concrete authorization, placeholder substitutions, and optional design job."""

    authorization: GatewayAuthorization
    concrete_body: dict[str, Any]
    design_job: design_jobs.DesignJob | None = None


@dataclass(frozen=True, slots=True)
class CaseObservation:
    """Immutable measured observation for one replayed `OlderCase`."""

    case_index: int
    tag: str
    kind: older.Kind
    again: bool
    hold_relation: older.HoldRelation
    authorization_requirement: older.AuthorizationRequirement
    declared_signature: str
    observed_signature: str
    fields_vector: str
    route_word: str
    authorization_id: str
    authorization_workspace_id: str
    authorization_key_hash: str
    authorization_usage_type: str
    authorization_endpoint_id: str
    authorization_candidate_endpoint_ids: tuple[str, ...]
    authorization_model_id: str
    authorization_candidate_model_ids: tuple[str, ...]
    authorization_credit_reservation_id: str | None
    authorization_estimated_microdollars: int
    authorization_additional_cost_reservation_microdollars: int
    authorization_has_pricing_snapshot: bool
    authorization_has_video_pricing_snapshot: bool
    outcome_kind: OutcomeKind
    finalization_attempted: bool
    charge_microdollars: int | None
    selected_endpoint_id: str | None
    selected_model_id: str | None
    selected_provider: str | None
    response_authorization_id: Any
    response_disposition: str | None
    response_finalization_outcome: str | None
    response_settled: bool | None
    response_already_settled: Any
    response_generation_id: str | None
    response_usage_type: str | None
    response_limit_usage_type: str | None
    response_region: str | None
    response_has_money_keys: bool
    response_cost: float | None
    response_input_tokens: int | None
    response_output_tokens: int | None
    response_reasoning_tokens: int | None
    response_cache_read_input_tokens: int | None
    http_status: int | None
    http_error_code: Any
    http_exception_class: str | None
    error_type: str | None
    error_message: str | None
    exception_type: str | None
    exception_message: str | None
    finalization: FinalizationRecord | None
    leased_handoff: LeasedHandoffRecord | None
    routing_observations: tuple[RoutingObservation, ...]
    post_commit_counts: tuple[int, int, int, int]
    hit_mask: int
    unexpected_storage_calls: tuple[str, ...]
    digest: str = ""


@dataclass(frozen=True)
class ReplayBundle:
    """Shared immutable result of one full-corpus replay pass."""

    observations: tuple[CaseObservation, ...]
    by_tag: dict[str, CaseObservation]
    line_bits: dict[tuple[str, int], int]
    tool_id_used: int
    total_digest: str = ""
    named_calls: dict[str, tuple[dict[str, Any], ...]] = dataclasses.field(default_factory=dict)
    # What each observed case's settle leaves on its authorization, by its tag.
    left: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)

    def hit(self, obs: CaseObservation, rel_path: str, line_number: int) -> bool:
        bit = self.line_bits[(rel_path, line_number)]
        return (obs.hit_mask & bit) != 0


def default_replay_settings(
    *,
    service_surface: str = "combined",
    broadcast_inline_drain_enabled: bool = False,
) -> Settings:
    """Isolated settings for older-wire replay (one-commit enabled)."""
    return Settings(
        environment="test",
        storage_backend="memory",
        service_surface=service_surface,
        settle_outbox_enabled=True,
        async_settle_enabled=False,
        broadcast_inline_drain_enabled=broadcast_inline_drain_enabled,
        sentry_dsn=None,
        internal_gateway_token=None,
        stripe_secret_key=None,
        stripe_webhook_secret=None,
    )


def _catalog_endpoint(model_id: str, provider: str, usage_type: str) -> ModelEndpoint:
    suffix = "byok" if usage_type == "BYOK" else "prepaid"
    endpoint_id = f"{model_id}@{provider}/{suffix}"
    ep = MODEL_ENDPOINTS.get(endpoint_id)
    if ep is None:
        raise KeyError(f"catalog endpoint not found: {endpoint_id}")
    return ep


def _with_default_secondary(
    ep1: ModelEndpoint,
    secondary_usage: str,
    *,
    require_secondary: bool = False,
) -> tuple[ModelEndpoint, ModelEndpoint | None]:
    if ep1.id in (DEFAULT_SECONDARY_ENDPOINT_ID, DEFAULT_SECONDARY_BYOK_ENDPOINT_ID):
        ep2_id = (
            DEFAULT_PRIMARY_BYOK_ENDPOINT_ID
            if secondary_usage == "BYOK"
            else DEFAULT_PRIMARY_ENDPOINT_ID
        )
        return ep1, MODEL_ENDPOINTS[ep2_id]
    if ep1.id in (DEFAULT_PRIMARY_ENDPOINT_ID, DEFAULT_PRIMARY_BYOK_ENDPOINT_ID):
        ep2_id = (
            DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
            if secondary_usage == "BYOK"
            else DEFAULT_SECONDARY_ENDPOINT_ID
        )
        return ep1, MODEL_ENDPOINTS[ep2_id]
    if require_secondary:
        raise ValueError(
            f"secondary_usage_type={secondary_usage!r} is unsupported for nondefault primary endpoint {ep1.id!r}"
        )
    return ep1, None


def _resolve_endpoints(
    req: older.AuthorizationRequirement,
) -> tuple[ModelEndpoint, ModelEndpoint | None]:
    """Resolve primary (and optional secondary) catalog endpoints strictly from `req`."""
    usage_suffix = "byok" if req.usage_type == "BYOK" else "prepaid"
    secondary_usage = req.secondary_usage_type or req.usage_type
    require_secondary = req.secondary_usage_type is not None
    if req.route_kind == "design" and req.model_id == design_billing.MODEL:
        if req.provider is None or req.provider == design_billing.PROVIDER:
            if require_secondary:
                raise ValueError(
                    f"secondary_usage_type={req.secondary_usage_type!r} is unsupported for design endpoint {JUICE_ENDPOINT.id!r}"
                )
            return JUICE_ENDPOINT, None
    if req.video_pricing_snapshot:
        video_mode = getattr(req, "video_mode", None)
        ep1 = (
            _catalog_endpoint(req.model_id, req.provider, req.usage_type)
            if req.model_id is not None and req.provider is not None
            else MODEL_ENDPOINTS[VIDEO_METERED_ENDPOINT_ID]
            if video_mode == "token" or req.pricing_fixture == "video_token_billed"
            else MODEL_ENDPOINTS[VIDEO_FIXED_ENDPOINT_ID]
        )
        if require_secondary:
            raise ValueError(
                f"secondary_usage_type={req.secondary_usage_type!r} is unsupported for video endpoint {ep1.id!r}"
            )
        return ep1, None
    if req.model_id is not None and req.provider is not None:
        ep1 = _catalog_endpoint(req.model_id, req.provider, req.usage_type)
        return _with_default_secondary(ep1, secondary_usage, require_secondary=require_secondary)
    if req.model_id is not None and req.pricing_fixture != "private_price_tier_basis":
        matches = [
            ep
            for ep in MODEL_ENDPOINTS.values()
            if ep.model_id == req.model_id
            and ep.id.endswith(f"/{usage_suffix}")
        ]
        if matches:
            if require_secondary:
                return _with_default_secondary(matches[0], secondary_usage, require_secondary=True)
            return matches[0], None
        if require_secondary:
            raise ValueError(
                f"secondary_usage_type={req.secondary_usage_type!r} is unsupported for model {req.model_id!r}"
            )
    if req.model_id is not None and require_secondary:
        raise ValueError(
            f"secondary_usage_type={req.secondary_usage_type!r} is unsupported for model {req.model_id!r}"
        )
    primary_id = (
        DEFAULT_PRIMARY_BYOK_ENDPOINT_ID
        if req.usage_type == "BYOK"
        else DEFAULT_PRIMARY_ENDPOINT_ID
    )
    secondary_id = (
        DEFAULT_SECONDARY_BYOK_ENDPOINT_ID
        if secondary_usage == "BYOK"
        else DEFAULT_SECONDARY_ENDPOINT_ID
    )
    return MODEL_ENDPOINTS[primary_id], MODEL_ENDPOINTS[secondary_id]


def primary_endpoint_id(req: older.AuthorizationRequirement) -> str:
    """Concrete primary endpoint ID `build_fixture` assigns to `req`."""
    if req.user_provided_model:
        if req.secondary_usage_type is not None:
            raise ValueError(
                f"secondary_usage_type={req.secondary_usage_type!r} is unsupported for user_provided_model"
            )
        return f"{req.model_id or DEFAULT_USER_MODEL_ID}@trustedrouter/credits"
    ep1, _ = _resolve_endpoints(req)
    return ep1.id


def _hold_microdollars(case: older.OlderCase, req: older.AuthorizationRequirement) -> int:
    explicit = getattr(req, "estimated_microdollars", None)
    if explicit is not None:
        return int(explicit)
    if req.route_kind == "design" and req.model_id == design_billing.MODEL:
        return design_billing.JUICE_V1.hold
    if req.route_kind == "fetch" and req.model_id == older.FETCH_MODEL_ID:
        return FETCH_PRICE_MICRODOLLARS
    if case.hold_relation == "default":
        return DEFAULT_HOLD_MICRODOLLARS
    base = DEFAULT_HOLD_BOUNDARY_BASE_MICRODOLLARS
    if case.hold_relation == "under":
        return base + 1
    if case.hold_relation == "at":
        return base
    return base - 1


def _substitute_placeholders(
    body: dict[str, Any],
    *,
    auth_id: str,
    first_endpoint: str,
    other_endpoint: str,
    first_model: str,
    other_model: str,
) -> dict[str, Any]:
    field_replacements: dict[str, dict[str, str]] = {
        "authorization_id": {older.AUTH_ID: auth_id},
        "endpoint": {older.FIRST_ENDPOINT: first_endpoint, older.OTHER_ENDPOINT: other_endpoint},
        "selected_endpoint": {older.FIRST_ENDPOINT: first_endpoint, older.OTHER_ENDPOINT: other_endpoint},
        "model": {older.FIRST_MODEL: first_model, older.OTHER_MODEL: other_model},
        "selected_model": {older.FIRST_MODEL: first_model, older.OTHER_MODEL: other_model},
    }
    concrete = dict(body)
    for key, replacements in field_replacements.items():
        value = concrete.get(key)
        if type(value) is str:
            stripped = value.strip()
            if stripped in replacements:
                concrete[key] = value.replace(stripped, replacements[stripped], 1)
    return concrete


OBSERVED_ID_PREFIX = "obs-"


def observed_fixture_token(signature: str) -> str:
    """Return a stable signature-derived id token disjoint from numeric case indices."""
    digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16]
    return f"{OBSERVED_ID_PREFIX}{digest}"


def _again_finalization_kwargs(
    id_suffix: str | int,
    again: bool,
    usage_type_value: str,
    model_id: str,
    provider: str,
    req: older.AuthorizationRequirement,
) -> dict[str, Any]:
    if not again:
        return {}
    outcome = req.finalized_outcome
    if outcome is None:
        return {"finalization_outcome": None}
    frozen_model = req.finalized_model_id or model_id
    frozen_provider = req.finalized_provider or provider
    frozen_usage = req.finalized_usage_type or usage_type_value
    frozen_region = req.finalized_region or DEFAULT_REGION
    if outcome == "refunded":
        return {
            "finalization_outcome": "refunded",
            "finalized_cost_microdollars": 0,
            "finalized_generation_id": None,
            "finalized_usage_type": frozen_usage,
            "finalized_model_id": frozen_model,
            "finalized_provider": frozen_provider,
            "finalized_region": frozen_region,
            "finalized_input_tokens": 0,
            "finalized_output_tokens": 0,
            "finalized_reasoning_tokens": 0,
            "finalized_cached_input_tokens": 0,
        }
    frozen_cost = (
        100 if req.finalized_cost_microdollars is None else int(req.finalized_cost_microdollars)
    )
    return {
        "finalization_outcome": outcome,
        "finalized_cost_microdollars": frozen_cost,
        "finalized_generation_id": f"gen-prior-{id_suffix}",
        "finalized_usage_type": frozen_usage,
        "finalized_model_id": frozen_model,
        "finalized_provider": frozen_provider,
        "finalized_region": frozen_region,
        "finalized_input_tokens": 120,
        "finalized_output_tokens": 45,
        "finalized_reasoning_tokens": 7,
        "finalized_cached_input_tokens": 30,
    }


def build_fixture(case: older.OlderCase, case_index: int) -> BuiltFixture:
    """Build a concrete `GatewayAuthorization`, concrete body, and optional `DesignJob`.

    Never reads token counts, quotes, or receipts from `case.body`.
    """
    req = case.authorization_requirement
    obs_token = (
        observed_fixture_token(older.signature_of(case))
        if case.tag.startswith("observed:")
        else None
    )
    id_suffix: str | int = obs_token if obs_token is not None else case_index
    auth_id = req.authorization_id or (
        f"gwa-corpus-{obs_token}" if obs_token is not None else f"gwa-corpus-{case_index:06d}"
    )
    usage_type = UsageType.BYOK if req.usage_type == "BYOK" else UsageType.CREDITS
    additional_reservation = (
        design_billing.JUICE_V1.hold
        if req.route_kind == "design" and req.model_id == design_billing.MODEL
        else int(req.additional_cost_reservation_microdollars or 0)
    )
    leased = bool(getattr(req, "leased", False))
    common_auth: dict[str, Any] = {
        "id": auth_id,
        "workspace_id": DEFAULT_WORKSPACE_ID,
        "key_hash": DEFAULT_KEY_HASH,
        "estimated_microdollars": _hold_microdollars(case, req),
        "credit_reservation_id": f"res-{auth_id}",
        "settled": case.again,
        "created_at": getattr(req, "created_at", DEFAULT_CREATED_AT),
        "region": DEFAULT_REGION,
        "tags": {"purpose": "synthetic_monitoring"} if req.synthetic else {},
        "additional_cost_reservation_microdollars": additional_reservation,
        "fastpath_envelope": "corpus-sealed-envelope" if leased else None,
        "fastpath_end_of_life": "2026-12-10T01:00:00+00:00" if leased else None,
    }

    if req.user_provided_model:
        if req.secondary_usage_type is not None:
            raise ValueError(
                f"secondary_usage_type={req.secondary_usage_type!r} is unsupported for user_provided_model"
            )
        user_model_id = req.model_id or DEFAULT_USER_MODEL_ID
        sentinel_endpoint_id = f"{user_model_id}@trustedrouter/credits"
        prompt_price = getattr(req, "user_model_prompt_price", None)
        completion_price = getattr(req, "user_model_completion_price", None)
        auth = GatewayAuthorization(
            **common_auth,
            model_id=user_model_id,
            provider="trustedrouter",
            usage_type=UsageType.CREDITS,
            requested_model_id=user_model_id,
            candidate_model_ids=[user_model_id],
            endpoint_id=sentinel_endpoint_id,
            candidate_endpoint_ids=[sentinel_endpoint_id],
            idempotency_key=f"idem-user-{id_suffix}",
            user_provided_model_id=user_model_id,
            user_provided_model_revision=1,
            user_model_prompt_price_microdollars_per_m=int(
                DEFAULT_USER_MODEL_PROMPT_PRICE if prompt_price is None else prompt_price
            ),
            user_model_completion_price_microdollars_per_m=int(
                DEFAULT_USER_MODEL_COMPLETION_PRICE if completion_price is None else completion_price
            ),
            user_model_owner_user_id=DEFAULT_USER_MODEL_OWNER_ID,
            **_again_finalization_kwargs(id_suffix, case.again, "Credits", user_model_id, "trustedrouter", req),
        )
        concrete_body = _substitute_placeholders(
            case.body,
            auth_id=auth_id,
            first_endpoint=sentinel_endpoint_id,
            other_endpoint="trustedrouter/other-user-model@trustedrouter/credits",
            first_model=user_model_id,
            other_model="trustedrouter/other-user-model",
        )
        return BuiltFixture(authorization=auth, concrete_body=concrete_body)

    ep1, ep2 = _resolve_endpoints(req)
    candidate_endpoints = [ep1.id] if ep2 is None else [ep1.id, ep2.id]
    candidate_models = [ep1.model_id] if ep2 is None else [ep1.model_id, ep2.model_id]
    other_endpoint = ep2.id if ep2 is not None else DEFAULT_SECONDARY_ENDPOINT_ID
    other_model = ep2.model_id if ep2 is not None else "openai/gpt-5.6-terra"
    if other_endpoint == ep1.id:
        other_endpoint, other_model = DEFAULT_PRIMARY_ENDPOINT_ID, "openai/gpt-5.6-luna"

    video_snapshot_str: str | None = None
    if req.video_pricing_snapshot:
        is_token_video = getattr(req, "video_mode", None) == "token" or req.pricing_fixture == "video_token_billed"
        limit = getattr(req, "video_output_token_limit", None)
        if limit is None:
            limit = DEFAULT_VIDEO_OUTPUT_TOKEN_LIMIT if is_token_video else 0
        video_snapshot_str = video_billing.video_pricing_snapshot((ep1,), output_token_limit=int(limit))

    pricing_snapshot_str: str | None = None
    stage_d_reason: str | None = None
    if req.pricing_snapshot == "required":
        doc = stage_d.endpoint_pricing_document((ep1,) if ep2 is None else (ep1, ep2))
        if req.route_kind == "fetch" and req.model_id == older.FETCH_MODEL_ID:
            doc["fetch_upstream_cost_microdollars"] = FETCH_UPSTREAM_COST_MICRODOLLARS
            stage_d_reason = stage_d.FETCH_SNAPSHOT_REASON
        else:
            stage_d_reason = {
                "speech": stage_d.SPEECH_SNAPSHOT_REASON,
                "transcription": stage_d.TRANSCRIPTION_SNAPSHOT_REASON,
            }.get(req.route_kind, "ok")
        pricing_snapshot_str = stage_d.canonical_pricing_snapshot(doc)

    if req.partner_mode == "top_level":
        requested_model_id, idempotency_key = req.requested_model_id, f"idem-partner-top-{id_suffix}"
    elif req.partner_mode == "internal":
        requested_model_id, idempotency_key = ep1.model_id, f"{req.idempotency_key_prefix or ''}{id_suffix}"
    else:
        requested_model_id = req.requested_model_id or ep1.model_id
        idempotency_key = (
            f"{req.idempotency_key_prefix}{id_suffix}" if req.idempotency_key_prefix else f"idem-corpus-{id_suffix}"
        )

    auth = GatewayAuthorization(
        **common_auth,
        model_id=ep1.model_id,
        provider=ep1.provider,
        usage_type=usage_type,
        requested_model_id=requested_model_id,
        candidate_model_ids=candidate_models,
        endpoint_id=ep1.id,
        candidate_endpoint_ids=candidate_endpoints,
        idempotency_key=idempotency_key,
        video_pricing_snapshot=video_snapshot_str,
        pricing_snapshot=pricing_snapshot_str,
        stage_d_reason=stage_d_reason,
        **_again_finalization_kwargs(id_suffix, case.again, usage_type.value, ep1.model_id, ep1.provider, req),
    )

    design_job: design_jobs.DesignJob | None = None
    if req.route_kind == "design" and req.model_id == design_billing.MODEL:
        design_job = design_jobs.DesignJob(
            id=design_jobs.public_id(auth_id),
            workspace_id=DEFAULT_WORKSPACE_ID,
            key_hash=DEFAULT_KEY_HASH,
            authorization_id=auth_id,
            tariff_version=design_billing.JUICE_V1.version,
            held_microdollars=design_billing.JUICE_V1.hold,
            next_poll=0,
            status=req.design_job_status or "settle_due",
            provider_id=f"gen_design_{id_suffix}",
            prompt_tokens=int(getattr(req, "design_prompt_tokens", DEFAULT_DESIGN_PROMPT_TOKENS)),
            completion_tokens=int(getattr(req, "design_completion_tokens", DEFAULT_DESIGN_COMPLETION_TOKENS)),
            images_generated=1,
            cost=int(getattr(req, "design_cost_microdollars", DEFAULT_DESIGN_COST_MICRODOLLARS)),
        )

    concrete_body = _substitute_placeholders(
        case.body, auth_id=auth_id, first_endpoint=ep1.id, other_endpoint=other_endpoint,
        first_model=ep1.model_id, other_model=other_model,
    )
    return BuiltFixture(authorization=auth, concrete_body=concrete_body, design_job=design_job)


def _left_by_the_first(cases: Iterable[older.OlderCase], settings: Settings | None) -> dict[str, dict[str, Any]]:
    """What the first settle of each observed retry left for it to answer with."""
    firsts = [dataclasses.replace(case, again=False) for case in cases
              if case.again and case.tag.startswith("observed:")]
    return replay_cases(firsts, settings=settings).left if firsts else {}


def _clone_authorization(auth: GatewayAuthorization) -> GatewayAuthorization:
    return dataclasses.replace(
        auth,
        candidate_model_ids=list(auth.candidate_model_ids),
        candidate_endpoint_ids=list(auth.candidate_endpoint_ids),
        tags=dict(auth.tags),
    )


class RecordingTypedStore:
    """Isolated TypedBillingStore that records one-commit finalization and rejects unexpected IO."""

    request_record_write_mode: str = "typed"

    def __init__(self) -> None:
        self._current_auth: GatewayAuthorization | None = None
        self._initial_auth: GatewayAuthorization | None = None
        self._current_design_job: design_jobs.DesignJob | None = None
        self._call_sink: Callable[[str, dict[str, Any]], None] | None = None
        self.finalization: FinalizationRecord | None = None
        self.finalization_attempts: int = 0
        self.unexpected_calls: list[str] = []
        self.left: dict[str, Any] = {}

    def begin_case(
        self,
        authorization: GatewayAuthorization,
        design_job: design_jobs.DesignJob | None = None,
        *,
        expected_authorization: GatewayAuthorization | None = None,
        call_sink: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._current_auth = authorization
        self._initial_auth = (
            expected_authorization if expected_authorization is not None else _clone_authorization(authorization)
        )
        self._current_design_job = design_job
        self._call_sink = call_sink
        self.finalization = None
        self.finalization_attempts = 0
        self.unexpected_calls.clear()
        self.left = {}

    def _unexpected(self, method: str, detail: Callable[[], str] | str | None = None) -> Any:
        idx = len(self.unexpected_calls)
        self.unexpected_calls.append(method)
        formatted = method
        if detail is not None:
            try:
                suffix = detail() if callable(detail) else detail
            except BaseException as exc:
                suffix = f"<unformattable {type(exc).__name__}>"
            formatted = f"{method}({suffix})"
            self.unexpected_calls[idx] = formatted
        raise UnexpectedStorageCallError(f"unexpected storage call during replay: {formatted}")

    def _bind_method(
        self, method: str, sig: inspect.Signature, args: tuple[Any, ...], kwargs: dict[str, Any],
        *, has_self: bool = True,
    ) -> dict[str, Any]:
        try:
            return _bind_production_call(sig, has_self=has_self, self_obj=self, args=args, kwargs=kwargs)
        except TypeError as exc:
            err = exc
            return cast(dict[str, Any], self._unexpected(method, lambda: f"TypeError: {err}"))

    def get_gateway_authorization(self, /, *args: Any, **kwargs: Any) -> GatewayAuthorization | None:
        bound_args = self._bind_method("get_gateway_authorization", _SIG_GET_GATEWAY_AUTH, args, kwargs)
        auth_id = bound_args["authorization_id"]
        if (
            isinstance(auth_id, str) and auth_id
            and self._initial_auth is not None and self._initial_auth.settled
            and auth_id == self._initial_auth.id
        ):
            if self._call_sink is not None:
                self._call_sink("store.get_gateway_authorization", bound_args)
            return _clone_authorization(self._initial_auth)
        return cast(GatewayAuthorization | None, self._unexpected("get_gateway_authorization", lambda: repr(auth_id)))

    def get_user_model(self, /, *args: Any, **kwargs: Any) -> Any:
        bound_args = self._bind_method("get_user_model", _SIG_GET_USER_MODEL, args, kwargs)
        model_id = bound_args["model_id"]
        if (
            isinstance(model_id, str) and model_id
            and self._initial_auth is not None
            and isinstance(self._initial_auth.user_provided_model_id, str)
            and self._initial_auth.user_provided_model_id == model_id
        ):
            if self._call_sink is not None:
                self._call_sink("store.get_user_model", bound_args)
            return None
        return self._unexpected("get_user_model", lambda: repr(model_id))

    def design_purchases(self, /, *args: Any, **kwargs: Any) -> design_jobs.DesignJobs:
        bound_args = self._bind_method("design_purchases", _SIG_DESIGN_PURCHASES, args, kwargs)
        if self._initial_auth is None or self._initial_auth.model_id != design_billing.MODEL or self._current_design_job is None:
            self._unexpected("design_purchases")
        if self._call_sink is not None:
            self._call_sink("store.design_purchases", bound_args)
        job = self._current_design_job

        def _get(*g_args: Any, **g_kwargs: Any) -> design_jobs.DesignJob | None:
            g_bound = self._bind_method("design_purchases.get", _SIG_DESIGN_PURCHASES_GET, g_args, g_kwargs, has_self=False)
            job_id = g_bound["id_"]
            if isinstance(job_id, str) and job is not None and job.id == job_id:
                if self._call_sink is not None:
                    self._call_sink("store.design_purchases.get", g_bound)
                return job
            return cast(design_jobs.DesignJob | None, self._unexpected("design_purchases.get", lambda: repr(job_id)))

        return design_jobs.DesignJobs(
            _get,
            lambda *_a, **_k: cast(bool, self._unexpected("design_purchases.swap")),
            lambda *_a, **_k: cast(list[dict[str, Any]], self._unexpected("design_purchases.due")),
        )

    def typed_settle_one_commit_result(self, /, *args: Any, **kwargs: Any) -> TypedFinalizeResult:
        self.finalization_attempts += 1
        bound_args = self._bind_method("typed_settle_one_commit_result", _SIG_ONE_COMMIT, args, kwargs)
        try:
            return self._record_one_commit(bound_args)
        except UnexpectedStorageCallError:
            raise
        except Exception as exc:
            err = exc
            return cast(TypedFinalizeResult, self._unexpected("typed_settle_one_commit_result", lambda: f"{type(err).__name__}: {err}"))

    def _record_one_commit(self, bound_args: dict[str, Any]) -> TypedFinalizeResult:
        authorization_id: str = bound_args["authorization_id"]
        settle_intent: SettleOutboxRow = bound_args["settle_intent"]
        success: Any = bound_args["success"]
        actual_microdollars: Any = bound_args["actual_microdollars"]
        generation: Generation | None = bound_args["generation"]
        user_model_payout: UserModelPayout | None = bound_args["user_model_payout"]
        authorization_snapshot: GatewayAuthorization | None = bound_args["authorization_snapshot"]
        refund_benchmark: ProviderBenchmarkSample | None = bound_args["refund_benchmark"]
        if self.finalization is not None:
            self._unexpected("duplicate typed_settle_one_commit_result")
        intent_kind, intent_res_id = settle_intent.intent_kind, settle_intent.reservation_id
        auth, initial_auth = self._current_auth, self._initial_auth
        if (
            auth is None or initial_auth is None
            or authorization_snapshot is None or authorization_snapshot is auth
            or authorization_snapshot != initial_auth or authorization_snapshot.id != authorization_id
            or authorization_snapshot.settlement != "local"
            or not isinstance(authorization_snapshot.credit_reservation_id, str)
            or not authorization_snapshot.credit_reservation_id
            or intent_res_id != initial_auth.credit_reservation_id
            or intent_kind != ("settle" if success else "refund")
        ):
            return cast(TypedFinalizeResult, self._unexpected("typed_settle_one_commit_result", "invalid reservation or authorization_snapshot"))
        if self._call_sink is not None:
            self._call_sink("store.typed_settle_one_commit_result", bound_args)
        self.finalization = FinalizationRecord(
            authorization_id=authorization_id,
            success=success,
            selected_usage_type=bound_args["selected_usage_type"],
            actual_microdollars=actual_microdollars,
            intent_authorization_id=settle_intent.authorization_id,
            intent_actual_cost_micro=settle_intent.actual_cost_micro,
            intent_reservation_id=intent_res_id,
            intent_selected_endpoint_id=settle_intent.selected_endpoint_id,
            intent_model_id=settle_intent.model_id,
            intent_selected_usage_type=settle_intent.selected_usage_type,
            intent_auto_refill_workspace_id=settle_intent.auto_refill_workspace_id,
            intent_settle_body_json=str(settle_intent.settle_body or ""),
            generation=GenerationRecord.from_generation(generation) if generation is not None else None,
            user_model_payout_present=user_model_payout is not None,
            user_model_payout_amount=user_model_payout.amount_microdollars if user_model_payout is not None else None,
            user_model_payout_owner=user_model_payout.owner_user_id if user_model_payout is not None else None,
            user_model_payout_model=user_model_payout.model_id if user_model_payout is not None else None,
            user_model_payout_payer_workspace_id=user_model_payout.payer_workspace_id if user_model_payout is not None else None,
            app_markup_payout_present=bound_args["app_markup_payout"] is not None,
            custom_model_markup_payout_present=bound_args["custom_model_markup_payout"] is not None,
            refund_benchmark=BenchmarkRecord.from_sample(refund_benchmark) if refund_benchmark is not None else None,
        )
        settled = _clone_authorization(initial_auth)
        settled.record_finalization(
            success=bool(success), actual_microdollars=actual_microdollars,
            selected_usage_type=bound_args["selected_usage_type"], generation=generation,
        )
        # Its generation's id is another in each run: a retry keeps its fixture's.
        self.left = {
            name: getattr(settled, name) for name in (
                "finalization_outcome", "finalized_cost_microdollars", "finalized_usage_type",
                "finalized_model_id", "finalized_provider", "finalized_region", "finalized_input_tokens",
                "finalized_output_tokens", "finalized_reasoning_tokens", "finalized_cached_input_tokens",
            )
        }
        return TypedFinalizeResult(finalized=True, activity_indexed=True, request_record_typed=True, outbox_marked=True)

    # Remaining TypedBillingStore protocol methods must never be called during replay.
    def authorize_gateway_typed(self, /, *_a: Any, **_k: Any) -> Any:
        return self._unexpected("authorize_gateway_typed")
    def typed_finalize_gateway_authorization(self, /, *_a: Any, **_k: Any) -> Any:
        return self._unexpected("typed_finalize_gateway_authorization")
    def typed_finalize_gateway(self, /, *_a: Any, **_k: Any) -> Any:
        return self._unexpected("typed_finalize_gateway")
    def read_typed_reservation(self, /, *_a: Any, **_k: Any) -> Any:
        return self._unexpected("read_typed_reservation")
    def is_typed_reservation(self, /, *_a: Any, **_k: Any) -> Any:
        return self._unexpected("is_typed_reservation")
    def get_typed_authorization_by_idempotency(self, /, *_a: Any, **_k: Any) -> Any:
        return self._unexpected("get_typed_authorization_by_idempotency")
    def typed_credit_snapshot(self, /, *_a: Any, **_k: Any) -> Any:
        return self._unexpected("typed_credit_snapshot")

    def __getattr__(self, name: str) -> Any:
        return lambda *_a, **_k: self._unexpected(name)


class RecordingRoutingState:
    """Isolated `ROUTING_STATE` double recording `observe` calls per case."""

    def __init__(self) -> None:
        self.observations: list[RoutingObservation] = []
        self.unexpected_calls: list[str] = []
        self._call_sink: Callable[[str, dict[str, Any]], None] | None = None

    def begin_case(self, *, call_sink: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.observations.clear()
        self.unexpected_calls.clear()
        self._call_sink = call_sink

    def _bind_and_sink(self, name: str, sig: inspect.Signature, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        try:
            bound_args = _bind_production_call(sig, has_self=True, self_obj=self, args=args, kwargs=kwargs)
        except TypeError as exc:
            self.unexpected_calls.append(f"{name}(TypeError: {exc})")
            raise
        if self._call_sink is not None:
            try:
                self._call_sink(name, bound_args)
            except Exception as exc:
                self.unexpected_calls.append(f"{name}({type(exc).__name__}: {exc})")
                raise
        return bound_args

    def observe(self, /, *args: Any, **kwargs: Any) -> None:
        b = self._bind_and_sink("routing_state.observe", _SIG_ROUTING_OBSERVE, args, kwargs)
        self.observations.append(
            RoutingObservation(endpoint_id=b["endpoint"], region=b["region"], latency=float(b["latency"]), throughput=float(b["throughput"]))
        )

    def remember(self, /, *args: Any, **kwargs: Any) -> None:
        self._bind_and_sink("routing_state.remember", _SIG_ROUTING_REMEMBER, args, kwargs)

    def release_provider_funding(self, /, *args: Any, **kwargs: Any) -> None:
        self._bind_and_sink("routing_state.release_provider_funding", _SIG_ROUTING_RELEASE_FUNDING, args, kwargs)

    def hold_provider_funding(self, /, *args: Any, **kwargs: Any) -> None:
        self._bind_and_sink("routing_state.hold_provider_funding", _SIG_ROUTING_HOLD_FUNDING, args, kwargs)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)

        def _unexpected_routing(*_args: Any, **_kwargs: Any) -> Any:
            self.unexpected_calls.append(f"routing_state.{name}")
            raise UnexpectedStorageCallError(f"unexpected routing call during replay: routing_state.{name}")

        return _unexpected_routing


class RecordingBackgroundTasks(BackgroundTasks):
    """Recording background queue that captures task identity and bound args without running tasks."""

    def __init__(self) -> None:
        super().__init__()
        self._call_sink: Callable[[str, dict[str, Any]], None] | None = None
        self._known_targets: dict[Any, tuple[str, inspect.Signature]] = {}
        self.unexpected_calls: list[str] = []

    def begin_case(
        self,
        *,
        call_sink: Callable[[str, dict[str, Any]], None] | None = None,
        known_targets: Mapping[Any, tuple[str, inspect.Signature]] | None = None,
    ) -> None:
        self.tasks.clear()
        self.unexpected_calls.clear()
        self._call_sink = call_sink
        self._known_targets = dict(known_targets) if known_targets is not None else {}

    def add_task(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        known = self._known_targets.get(func)
        if known is not None:
            task_name, sig = known
        else:
            task_name = f"{getattr(func, '__module__', '')}.{getattr(func, '__qualname__', repr(func))}"
            sig = inspect.signature(func)
        try:
            bound_args = _bind_production_call(
                sig, has_self=False, self_obj=None, args=args, kwargs=kwargs,
            )
        except TypeError as exc:
            self.unexpected_calls.append(f"background_tasks.add_task({task_name}, TypeError: {exc})")
            raise
        if self._call_sink is not None:
            try:
                self._call_sink("background_tasks.add_task", {"task": task_name, "args": bound_args})
            except Exception as exc:
                self.unexpected_calls.append(
                    f"background_tasks.add_task({task_name}, {type(exc).__name__}: {exc})"
                )
                raise

    async def __call__(self) -> None:
        return None


def resolve_function_code(obj: Any) -> CodeType:
    """Resolve the underlying code object, unwrapping decorators and properties."""
    if isinstance(obj, property):
        obj = obj.fget
    elif isinstance(obj, (classmethod, staticmethod)):
        obj = obj.__func__
    unwrapped = inspect.unwrap(obj)
    return cast(CodeType, unwrapped.__code__)


def default_watched_targets() -> tuple[tuple[str, Any, tuple[int, ...]], ...]:
    """Minimal fallback target when a caller does not supply inventory-derived targets."""
    code = resolve_function_code(gateway._settle_gateway_authorization)
    first_exec = next(ln for _, _, ln in code.co_lines() if ln is not None)
    return (
        (
            "src/trusted_router/routes/internal/gateway.py",
            gateway._settle_gateway_authorization,
            (first_exec,),
        ),
    )


def _acquire_monitoring_tool_id() -> int:
    """Acquire an unused private `sys.monitoring` tool ID without disturbing coverage."""
    for candidate in (4, 3, 2, 0, 5):
        if sys.monitoring.get_tool(candidate) is None:
            sys.monitoring.use_tool_id(candidate, "older_corpus_replay")
            return candidate
    raise RuntimeError("no free sys.monitoring tool ID available")


def _extract_http_error(exc: HTTPException) -> tuple[str | None, str, Any]:
    detail = exc.detail
    if isinstance(detail, dict):
        err = detail.get("error")
        if isinstance(err, dict):
            err_type = err.get("type")
            msg = err.get("message")
            return (
                str(err_type) if err_type is not None else None,
                str(msg) if msg is not None else json.dumps(detail, sort_keys=True),
                err.get("code"),
            )
        return None, json.dumps(detail, sort_keys=True), None
    return None, str(detail), None


def replay_cases(
    cases: Iterable[older.OlderCase],
    *,
    declared_signatures: Iterable[str] | None = None,
    watched: tuple[tuple[str, Any, tuple[int, ...]], ...] | None = None,
    settings: Settings | None = None,
    fixture_builder: Callable[[older.OlderCase, int], BuiltFixture] = build_fixture,
    normalize_nondeterministic: bool = True,
) -> ReplayBundle:
    """Replay every `OlderCase` through the real handler with selective tracing."""
    case_list = list(cases)
    declared_list = (
        list(declared_signatures) if declared_signatures is not None else None
    )
    if declared_list is not None and len(declared_list) != len(case_list):
        raise ValueError("declared_signatures length must match cases length")
    replay_settings = settings or default_replay_settings()
    replay_settings_snapshot = replay_settings.model_copy(deep=True)
    settings_by_flags: dict[tuple[str, bool], tuple[Settings, Settings]] = {}
    if settings is None:
        settings_by_flags[("combined", False)] = (replay_settings, replay_settings_snapshot)
        for c in case_list:
            flag_key = (
                c.authorization_requirement.service_surface,
                c.authorization_requirement.inline_drain,
            )
            if flag_key not in settings_by_flags:
                built_settings = default_replay_settings(
                    service_surface=flag_key[0],
                    broadcast_inline_drain_enabled=flag_key[1],
                )
                settings_by_flags[flag_key] = (built_settings, built_settings.model_copy(deep=True))
    targets = watched if watched is not None else default_watched_targets()
    left_by_the_first = _left_by_the_first(case_list, settings)
    left: dict[str, dict[str, Any]] = {}

    code_line_bits: dict[CodeType, dict[int, int]] = {}
    line_bits: dict[tuple[str, int], int] = {}
    watched_codes: list[CodeType] = []
    seen_codes: set[CodeType] = set()
    next_bit = 0

    for rel_path, fn_obj, lines in targets:
        code = resolve_function_code(fn_obj)
        if code not in seen_codes:
            seen_codes.add(code)
            watched_codes.append(code)
            code_line_bits[code] = {}
        exec_lines = {ln for _, _, ln in code.co_lines() if ln is not None}
        by_line = code_line_bits[code]
        for ln in lines:
            if ln not in exec_lines:
                raise ValueError(f"line {ln} is not executable in {rel_path} ({code.co_qualname})")
            key = (rel_path, ln)
            if key not in line_bits:
                bit = 1 << next_bit
                next_bit += 1
                line_bits[key] = bit
            else:
                bit = line_bits[key]
            by_line[ln] = bit

    store = RecordingTypedStore()
    assert isinstance(store, TypedBillingStore)
    routing_state = RecordingRoutingState()
    bg_queue = RecordingBackgroundTasks()

    current_mask = 0
    current_observed_sigs: list[str] = []
    current_leased: LeasedHandoffRecord | None = None
    current_calls: list[dict[str, Any]] = []
    current_post_commit = [0, 0, 0, 0]
    interned_post_commit: dict[tuple[int, int, int, int], tuple[int, int, int, int]] = {}
    interned_str_tuples: dict[tuple[str, ...], tuple[str, ...]] = {}
    interned_strs: dict[str, str] = {}
    current_settings = replay_settings
    expected_settings = replay_settings_snapshot
    current_pre_auth: GatewayAuthorization | None = None
    current_bg: RecordingBackgroundTasks | None = None
    case_window_start = dt.datetime.now(dt.UTC).replace(microsecond=0)
    disable_sentinel = sys.monitoring.DISABLE

    def _record_call(call_name: str, bound_args: dict[str, Any]) -> None:
        if call_name == "gateway._schedule_auto_refill":
            current_post_commit[0] += 1
            if current_pre_auth is not None:
                ws_id, auth_id = bound_args.get("workspace_id"), bound_args.get("authorization_id")
                if (
                    type(ws_id) is not str
                    or ws_id != current_pre_auth.workspace_id
                    or type(auth_id) is not str
                    or auth_id != current_pre_auth.id
                    or bound_args.get("background_tasks") is not current_bg
                ):
                    raise AssertionError(
                        f"invalid _schedule_auto_refill identities: "
                        f"workspace_id={ws_id!r}, authorization_id={auth_id!r}"
                    )
        elif call_name == "gateway._schedule_successful_settle_followups":
            current_post_commit[1] += 1
            if current_pre_auth is not None:
                auth_arg = bound_args.get("authorization")
                if (
                    not isinstance(auth_arg, GatewayAuthorization)
                    or auth_arg != current_pre_auth
                    or bound_args.get("background_tasks") is not current_bg
                ):
                    raise AssertionError(
                        f"invalid _schedule_successful_settle_followups authorization: {auth_arg!r}"
                    )
        elif call_name == "background_tasks.add_task" and bound_args.get("task") == "gateway.drain_broadcast_queue":
            current_post_commit[2] += 1
        elif call_name == "gateway.drain_broadcast_queue":
            current_post_commit[3] += 1
        window_end = dt.datetime.now(dt.UTC).replace(microsecond=0) + dt.timedelta(seconds=2)
        canon_args = {
            k: canonicalize_value(
                v,
                field_name=k,
                replay_settings=current_settings,
                replay_settings_snapshot=expected_settings,
                replay_store=store,
                replay_background_tasks=current_bg,
                window_start=case_window_start,
                window_end=window_end,
                normalize=normalize_nondeterministic,
            )
            for k, v in bound_args.items()
        }
        current_calls.append({"call": call_name, "args": canon_args})

    def _on_line(code: CodeType, line_number: int) -> Any:
        nonlocal current_mask
        bit = code_line_bits[code].get(line_number)
        if bit is None:
            return disable_sentinel
        current_mask |= bit
        return None

    def _record_older_settle(body: Any, authorization: Any, *, success: bool) -> None:
        current_observed_sigs.append(
            shape_counts.older_settle_signature(body, authorization, success=success)
        )

    def _bind_hook_call(call_name: str, sig: inspect.Signature, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        try:
            bound_args = _bind_production_call(
                sig, has_self=False, self_obj=None, args=args, kwargs=kwargs
            )
        except TypeError as exc:
            store.unexpected_calls.append(f"{call_name}(TypeError: {exc})")
            raise
        try:
            _record_call(call_name, bound_args)
        except Exception as exc:
            store.unexpected_calls.append(f"{call_name}({type(exc).__name__}: {exc})")
            raise
        return bound_args

    def _make_suppressed_hook(
        attr_name: str, sig: inspect.Signature, return_value: Any
    ) -> Callable[..., Any]:
        call_name = f"gateway.{attr_name}"

        def _hook(*args: Any, **kwargs: Any) -> Any:
            bound_args = _bind_hook_call(call_name, sig, args, kwargs)
            if attr_name == "should_drain_inline":
                return bool(getattr(bound_args.get("settings"), "broadcast_inline_drain_enabled", False))
            return return_value

        return _hook

    def _record_leased_handoff(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal current_leased
        bound_args = _bind_hook_call("gateway._settle_leased_authorization", _SIG_LEASED_SETTLE, args, kwargs)
        authorization: GatewayAuthorization = bound_args["authorization"]
        raw_success, actual_cost = bound_args["success"], bound_args["actual_cost"]
        sel_usage = bound_args["selected_usage_type"]
        usage_str = sel_usage.value if isinstance(sel_usage, UsageType) else str(sel_usage)
        gen: Generation | None = bound_args["generation"]
        bench: ProviderBenchmarkSample | None = bound_args["refund_benchmark"]
        intent: SettleOutboxRow | None = bound_args["settle_intent"]
        model_id, provider = str(bound_args["generation_model_id"]), str(bound_args["generation_provider"])
        current_leased = LeasedHandoffRecord(
            authorization_id=authorization.id,
            success=raw_success,
            selected_usage_type=sel_usage,
            actual_cost=actual_cost,
            intent_authorization_id=intent.authorization_id if intent is not None else None,
            intent_actual_cost_micro=intent.actual_cost_micro if intent is not None else None,
            intent_selected_endpoint_id=intent.selected_endpoint_id if intent else None,
            intent_model_id=intent.model_id if intent is not None else None,
            intent_selected_usage_type=intent.selected_usage_type if intent is not None else None,
            generation=GenerationRecord.from_generation(gen) if gen else None,
            refund_benchmark=BenchmarkRecord.from_sample(bench) if bench is not None else None,
        )
        return {
            "data": {
                "authorization_id": authorization.id, "settled": True, "disposition": "leased_handoff",
                "finalization_outcome": "settled" if raw_success else "refunded",
                "cost_microdollars": actual_cost, "usage_type": usage_str,
                "model": model_id, "provider": provider,
            }
        }

    def _of_type(mapping: dict[str, Any], key: str, typ: type[Any]) -> Any:
        val = mapping.get(key)
        return val if type(val) is typ else None

    observations: list[CaseObservation] = []
    by_tag: dict[str, CaseObservation] = {}
    named_calls: dict[str, tuple[dict[str, Any], ...]] = {}
    tool_id = -1

    with contextlib.ExitStack() as stack:
        previous_store = storage._STORE_PROXY.target
        stack.callback(storage.configure_store, previous_store)
        storage.configure_store(cast(Store, store))

        suppressed_hooks: list[tuple[str, inspect.Signature, Callable[..., Any]]] = [
            (attr_name, sig, _make_suppressed_hook(attr_name, sig, ret_val))
            for attr_name, sig, ret_val in _SUPPRESSED_GATEWAY_HELPERS
        ]
        hook_targets: dict[Any, tuple[str, inspect.Signature]] = {
            hook_fn: (f"gateway.{attr_name}", sig) for attr_name, sig, hook_fn in suppressed_hooks
        }
        patches: tuple[tuple[Any, str, Any], ...] = (
            (gateway, "ROUTING_STATE", routing_state),
            *((gateway, attr_name, hook_fn) for attr_name, _sig, hook_fn in suppressed_hooks),
            (gateway, "_settle_leased_authorization", _record_leased_handoff),
            (shape_counts, "older_settle", _record_older_settle),
            (gateway.logger, "disabled", True),
        )
        for target_obj, attr_name, replacement in patches:
            previous_val = getattr(target_obj, attr_name)
            stack.callback(setattr, target_obj, attr_name, previous_val)
            setattr(target_obj, attr_name, replacement)

        tool_id = _acquire_monitoring_tool_id()
        armed_codes: list[CodeType] = []

        def _teardown_monitoring() -> None:
            first_exc: BaseException | None = None
            failed_codes: list[CodeType] = []
            for code in reversed(armed_codes):
                try:
                    sys.monitoring.set_local_events(tool_id, code, 0)
                except BaseException as exc:
                    if first_exc is None:
                        first_exc = exc
                    failed_codes.append(code)
            for code in failed_codes:
                if sys.monitoring.get_local_events(tool_id, code) != 0:
                    try:
                        sys.monitoring.set_local_events(tool_id, code, 0)
                    except BaseException as exc:
                        if first_exc is None:
                            first_exc = exc
            try:
                sys.monitoring.register_callback(tool_id, sys.monitoring.events.LINE, None)
            except BaseException as exc:
                if first_exc is None:
                    first_exc = exc
            remaining = [
                (code.co_qualname, sys.monitoring.get_local_events(tool_id, code))
                for code in armed_codes
                if sys.monitoring.get_local_events(tool_id, code) != 0
            ]
            if remaining:
                msg = (
                    f"refusing to release contaminated sys.monitoring tool ID {tool_id}; "
                    f"residual local event masks: {remaining}"
                )
                if first_exc is not None:
                    raise RuntimeError(msg) from first_exc
                raise RuntimeError(msg)
            sys.monitoring.free_tool_id(tool_id)
            if first_exc is not None:
                raise first_exc

        stack.callback(_teardown_monitoring)
        sys.monitoring.register_callback(tool_id, sys.monitoring.events.LINE, _on_line)
        for code in watched_codes:
            armed_codes.append(code)
            sys.monitoring.set_local_events(tool_id, code, sys.monitoring.events.LINE)

        for idx, case in enumerate(case_list):
            declared_sig = (
                declared_list[idx] if declared_list is not None else older.signature_of(case)
            )
            sig_match = older._OLDER_SIGNATURE_RE.fullmatch(declared_sig)
            assert sig_match is not None, declared_sig
            fields_vector = sig_match.group("fields")
            route_word = sig_match.group("route")

            built = fixture_builder(case, idx)
            if case.tag in left_by_the_first:
                built = dataclasses.replace(built, authorization=dataclasses.replace(
                    built.authorization, **left_by_the_first[case.tag]))
            pre_auth = _clone_authorization(built.authorization)
            current_pre_auth = pre_auth
            raw_json = json.dumps(built.concrete_body, separators=(",", ":"))
            validated = GatewaySettleRequest.model_validate_json(raw_json)

            if settings is None:
                flag_key = (
                    case.authorization_requirement.service_surface,
                    case.authorization_requirement.inline_drain,
                )
                current_settings, expected_settings = settings_by_flags[flag_key]
            else:
                current_settings, expected_settings = replay_settings, replay_settings_snapshot
            current_bg = bg_queue if case.authorization_requirement.with_background_tasks else None
            case_window_start = dt.datetime.now(dt.UTC).replace(microsecond=0) - dt.timedelta(seconds=2)
            current_calls.clear()
            current_post_commit[0] = 0
            current_post_commit[1] = 0
            current_post_commit[2] = 0
            current_post_commit[3] = 0
            store.begin_case(
                built.authorization,
                built.design_job,
                expected_authorization=pre_auth,
                call_sink=_record_call,
            )
            routing_state.begin_case(call_sink=_record_call)
            bg_queue.begin_case(call_sink=_record_call, known_targets=hook_targets)
            current_mask = 0
            current_observed_sigs.clear()
            current_leased = None

            outcome_kind: OutcomeKind
            data: dict[str, Any] = {}
            http_status: int | None = None
            http_error_code: Any = None
            http_exception_class: str | None = None
            error_type: str | None = None
            error_message: str | None = None
            exception_type: str | None = None
            exception_message: str | None = None
            response_record: dict[str, Any]
            exception_record: dict[str, Any] | None = None

            try:
                response = gateway._settle_gateway_authorization(
                    validated,
                    success=case.success,
                    settings=current_settings,
                    background_tasks=current_bg,
                    _authorization=built.authorization,
                )
            except HTTPException as exc:
                outcome_kind, http_status = "http_refusal", exc.status_code
                http_exception_class = type(exc).__name__
                http_headers = _normalize_http_headers(exc.headers)
                error_type, error_message, http_error_code = _extract_http_error(exc)
                response_record = {
                    "exception_class": http_exception_class,
                    "status": exc.status_code,
                    "headers": [[k, v] for k, v in http_headers],
                    "body": canonicalize_value(
                        exc.detail,
                        replay_settings=current_settings,
                        replay_store=store,
                        normalize=normalize_nondeterministic,
                    ),
                }
            except Exception as exc:
                expected_priority_msg = (
                    f"OpenAI Priority processing is unavailable for {pre_auth.model_id}"
                )
                if (
                    type(exc) is ValueError
                    and case.authorization_requirement.pricing_fixture == "openai_no_priority"
                    and pre_auth.provider == "openai"
                    and pre_auth.pricing_snapshot is None
                    and validated.service_tier == "priority"
                    and str(exc) == expected_priority_msg
                ):
                    outcome_kind, exception_type, exception_message = "expected_exception", type(exc).__name__, str(exc)
                    response_record = {"status": None, "headers": [], "body": None}
                    exception_record = {"type": exception_type, "message": exception_message}
                else:
                    raise
            else:
                assert isinstance(response, dict) and set(response) == {"data"} and isinstance(response["data"], dict), (
                    case.tag, type(response),
                )
                data = response["data"]
                response_record = {
                    "status": 200,
                    "headers": [],
                    "body": canonicalize_value(
                        response,
                        replay_settings=current_settings,
                        replay_store=store,
                        normalize=normalize_nondeterministic,
                    ),
                }
                if current_leased is not None:
                    outcome_kind = "leased_handoff"
                elif bool(data.get("already_settled", False)):
                    outcome_kind = "already_finalized"
                else:
                    outcome_kind = "finalized_settle" if case.success else "finalized_refund"

            if built.authorization != pre_auth:
                raise AssertionError(f"{case.tag}: handler mutated authorization object in place")
            if current_settings != expected_settings:
                raise AssertionError(f"{case.tag}: handler mutated settings object in place")
            if store.unexpected_calls:
                raise AssertionError(f"{case.tag}: unexpected storage calls {tuple(store.unexpected_calls)}")
            if routing_state.unexpected_calls:
                raise AssertionError(f"{case.tag}: unexpected routing calls {tuple(routing_state.unexpected_calls)}")
            if bg_queue.unexpected_calls:
                raise AssertionError(f"{case.tag}: unexpected background task calls {tuple(bg_queue.unexpected_calls)}")
            if len(current_observed_sigs) != 1 or current_observed_sigs[0] != declared_sig:
                raise AssertionError(
                    f"{case.tag}: shape observation mismatch: count={len(current_observed_sigs)} "
                    f"observed={tuple(current_observed_sigs)!r} declared={declared_sig!r}"
                )
            current_observed_sig = current_observed_sigs[0]

            canonical_record: dict[str, Any] = {
                "tag": case.tag,
                "outcome_kind": outcome_kind,
                "observed_signature": current_observed_sig,
                "response": response_record,
                "exception": exception_record,
                "calls": list(current_calls),
            }
            obs_digest = digest_canonical_record(canonical_record)

            cand_eps = tuple(pre_auth.candidate_endpoint_ids)
            cand_models = tuple(pre_auth.candidate_model_ids)
            obs = CaseObservation(
                case_index=idx, tag=case.tag, kind=case.kind, again=case.again,
                hold_relation=case.hold_relation, authorization_requirement=case.authorization_requirement,
                declared_signature=declared_sig, observed_signature=current_observed_sig,
                fields_vector=interned_strs.setdefault(fields_vector, fields_vector),
                route_word=interned_strs.setdefault(route_word, route_word),
                authorization_id=pre_auth.id, authorization_workspace_id=pre_auth.workspace_id,
                authorization_key_hash=pre_auth.key_hash,
                authorization_usage_type=pre_auth.usage_type.value,
                authorization_endpoint_id=str(pre_auth.endpoint_id or ""),
                authorization_candidate_endpoint_ids=interned_str_tuples.setdefault(cand_eps, cand_eps),
                authorization_model_id=pre_auth.model_id,
                authorization_candidate_model_ids=interned_str_tuples.setdefault(cand_models, cand_models),
                authorization_credit_reservation_id=pre_auth.credit_reservation_id,
                authorization_estimated_microdollars=pre_auth.estimated_microdollars,
                authorization_additional_cost_reservation_microdollars=pre_auth.additional_cost_reservation_microdollars,
                authorization_has_pricing_snapshot=pre_auth.pricing_snapshot is not None,
                authorization_has_video_pricing_snapshot=pre_auth.video_pricing_snapshot is not None,
                outcome_kind=outcome_kind, finalization_attempted=store.finalization_attempts > 0,
                response_has_money_keys=("cost" in data or "cost_microdollars" in data),
                charge_microdollars=_of_type(data, "cost_microdollars", int),
                selected_endpoint_id=(
                    current_leased.intent_selected_endpoint_id if current_leased is not None else data.get("endpoint_id")
                ),
                selected_model_id=data.get("model"), selected_provider=data.get("provider"),
                response_authorization_id=data.get("authorization_id"),
                response_disposition=data.get("disposition"),
                response_finalization_outcome=data.get("finalization_outcome"),
                response_settled=_of_type(data, "settled", bool),
                response_already_settled=data.get("already_settled", False),
                response_generation_id=data.get("generation_id"),
                response_usage_type=data.get("usage_type"),
                response_limit_usage_type=data.get("limit_usage_type"),
                response_region=data.get("region"),
                response_cost=_of_type(data, "cost", float),
                response_input_tokens=_of_type(data, "input_tokens", int),
                response_output_tokens=_of_type(data, "output_tokens", int),
                response_reasoning_tokens=_of_type(data, "reasoning_tokens", int),
                response_cache_read_input_tokens=_of_type(data, "cache_read_input_tokens", int),
                http_status=http_status, http_error_code=http_error_code, http_exception_class=http_exception_class, error_type=error_type, error_message=error_message,
                exception_type=exception_type, exception_message=exception_message,
                finalization=store.finalization, leased_handoff=current_leased,
                routing_observations=tuple(routing_state.observations),
                post_commit_counts=interned_post_commit.setdefault(
                    (
                        current_post_commit[0],
                        current_post_commit[1],
                        current_post_commit[2],
                        current_post_commit[3],
                    ),
                    (
                        current_post_commit[0],
                        current_post_commit[1],
                        current_post_commit[2],
                        current_post_commit[3],
                    ),
                ),
                hit_mask=current_mask,
                unexpected_storage_calls=tuple(store.unexpected_calls),
                digest=obs_digest,
            )
            observations.append(obs)
            if case.tag:
                if case.tag in by_tag:
                    raise AssertionError(f"duplicate case tag in replay: {case.tag!r}")
                by_tag[case.tag] = obs
                if case.tag.startswith("named:"):
                    named_calls[case.tag] = tuple(current_calls)
                if case.tag.startswith("observed:") and store.left:
                    left[case.tag] = store.left

    return ReplayBundle(
        observations=tuple(observations),
        by_tag=by_tag,
        line_bits=line_bits,
        tool_id_used=tool_id,
        total_digest=compute_total_digest(obs.digest for obs in observations),
        named_calls=named_calls,
        left=left,
    )


def validate_refused_before_handler(refused_cases: Iterable[older.RefusedCase]) -> list[tuple[str, tuple[str, ...], str]]:
    """Verify every schema-refused body fails JSON validation before reaching the handler."""
    results: list[tuple[str, tuple[str, ...], str]] = []
    for refused in refused_cases:
        raw_json = json.dumps(refused.body, separators=(",", ":"))
        try:
            GatewaySettleRequest.model_validate_json(raw_json)
        except ValidationError as exc:
            first_err = exc.errors()[0]
            loc = tuple(str(part) for part in first_err["loc"])
            err_type = str(first_err["type"])
            results.append((refused.tag, loc, err_type))
        else:
            raise AssertionError(
                f"schema-refused case {refused.tag!r} unexpectedly validated: {refused.body!r}"
            )
    return results
