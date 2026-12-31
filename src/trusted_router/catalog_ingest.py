"""Import-time catalog ingestion: builds the model + endpoint registries from
the OpenRouter snapshot and the provider-native manifests, and seeds embeddings.

Extracted from catalog.py (#38). Pure producers — they take the static data +
pricing helpers and RETURN model/endpoint dicts; they never read the live
MODELS/MODEL_ENDPOINTS registries (catalog.py owns those and does the import-time
merge). No dependency on catalog.py, so no import cycle.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from typing import Any

from trusted_router import provider_contracts, refreshed_data, tencent_media
from trusted_router.catalog_capabilities import (
    manifest_supported_parameters,
    union_supported_parameters,
)
from trusted_router.catalog_data import (
    _DECISION_SPECS,
    _EMBEDDING_SPECS,
    _PROVIDER_SERVED_MODEL_ALLOWLIST,
    _PROVIDER_UNSERVED_CREDITS_MODELS,
    _UNSERVED_CREDITS_MODELS,
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    META_MODEL_IDS,
    PROVIDERS,
    Model,
    ModelDocumentation,
    ModelEndpoint,
    _EmbeddingSpec,
    maker_provider_slug,
)
from trusted_router.closed_weight_routes import closed_weight_route_disallowed
from trusted_router.image_generation import (
    GOOGLE_SQUARE_IMAGES,
    OPENAI_IMAGE_26,
    OPENAI_IMAGE_MODEL_IDS,
)
from trusted_router.model_aliases import merge_openrouter_model_rows
from trusted_router.pricing import (
    PriceTier,
    _as_positive_int,
    _customer_price,
    _customer_price_from_dollars_per_token,
    _flat_tier,
    _optional_customer_price_from_dollars_per_token,
    _priced,
    _provider_manifest_cached_customer_price,
    _provider_manifest_customer_price,
    _provider_manifest_exact_integer,
    _provider_manifest_optional_price_cost,
    _provider_manifest_price_cost,
    _provider_manifest_price_scale,
    _provider_manifest_price_tiers,
    _read_pricing_tiers,
    customer_fixed_price_microdollars,
    provider_manifest_price_profile_is_valid,
)
from trusted_router.provider_contract import (
    PROVIDER_MODEL_DOCUMENTATION_FIELDS,
    PROVIDER_MODEL_DOCUMENTATION_MAX_LENGTHS,
)
from trusted_router.provider_contracts import (
    BASETEN_SYSTEMONE_PREFIX,
    COHERE_COMMAND_NATIVE,
    DECISION_MODELS_PROVIDERS,
    DEEPINFRA_DECISIONS,
    FIREWORKS_NATIVE_PROTOCOLS,
    INPUT_ONLY_PROVIDER_MODELS,
    PHALA_QWEN_EMBED,
    PHALA_QWEN_NATIVE,
    PREPAID_PROVIDER_HOLD_REASONS,
    STEALTH_ELIZA_QUARK,
    STEALTH_RED_DOLPHIN,
    SYSTEM_ONE_ROUTES,
    baseten_systemone_model_reviewed,
    decision_models_id,
    provider_model_operator_held,
    provider_model_uses_passthrough_retail_price,
)
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.provider_manifest_policy import (
    EXPIRED_PROVIDER_MANIFEST as _EXPIRED_PROVIDER_MANIFEST,
)
from trusted_router.provider_manifest_policy import (
    EXPIRING_PROVIDER_MANIFEST_SLUGS,
    ROW_ONLY_PRICE_DEADLINES,
    decision_manifest_price_is_valid,
    onton_intro_price_is_valid,
    provider_manifest_row_price_is_valid,
    provider_manifest_row_pricing_deadlines,
)
from trusted_router.provider_manifest_policy import (
    provider_manifest_valid_until as _provider_manifest_valid_until,
)


def _positive_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    parsed = float(value)
    return parsed if parsed > 0 else None


_SUPPORTED_GATEWAY_MODALITIES = frozenset({"text", "image"})


def _modalities(value: object, *, default: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(value, list):
        return default
    normalized = tuple(
        dict.fromkeys(
            item.strip().lower()
            for item in value
            if (
                isinstance(item, str)
                and item.strip()
                and item.strip().lower() in _SUPPORTED_GATEWAY_MODALITIES
            )
        )
    )
    return normalized or default


def _merged_output_modalities(existing: Model, model: Model) -> tuple[str, ...]:
    """What a model outputs once a second catalog row for the same id is merged in.

    The merge keeps the first row's capability flags, so an embedding row must
    not add "embeddings" to a chat model that shares its id, or the reverse."""
    if existing.supports_embeddings != model.supports_embeddings:
        return existing.output_modalities
    return tuple(dict.fromkeys((*existing.output_modalities, *model.output_modalities)))


def _model_documentation(value: object) -> ModelDocumentation | None:
    if not isinstance(value, dict) or set(value) != set(PROVIDER_MODEL_DOCUMENTATION_FIELDS):
        return None
    fields = {field: value.get(field) for field in PROVIDER_MODEL_DOCUMENTATION_FIELDS}
    if any(
        not isinstance(item, str)
        or not item
        or len(item) > PROVIDER_MODEL_DOCUMENTATION_MAX_LENGTHS[field]
        for field, item in fields.items()
    ):
        return None
    return ModelDocumentation(
        description=str(fields["description"]),
        input_format=str(fields["input_format"]),
        output_format=str(fields["output_format"]),
        example_input=str(fields["example_input"]),
        example_output=str(fields["example_output"]),
    )


def _endpoint(
    model: Model,
    *,
    usage_type: str,
    provider: str | None = None,
    upstream_id: str | None = None,
) -> ModelEndpoint:
    provider_slug = provider or model.provider
    suffix = "byok" if usage_type.lower() == "byok" else "prepaid"
    return ModelEndpoint(
        id=f"{model.id}@{provider_slug}/{suffix}",
        model_id=model.id,
        provider=provider_slug,
        usage_type="BYOK" if usage_type.lower() == "byok" else "Credits",
        upstream_id=upstream_id or model.upstream_id,
        context_length=model.context_length,
        supported_parameters=union_supported_parameters(
            model.supported_parameters,
            manifest_supported_parameters(
                {},
                supports_chat=model.supports_chat,
                supports_embeddings=model.supports_embeddings,
            ),
        ),
        prompt_price_microdollars_per_million_tokens=model.prompt_price_microdollars_per_million_tokens,
        completion_price_microdollars_per_million_tokens=model.completion_price_microdollars_per_million_tokens,
        published_prompt_price_microdollars_per_million_tokens=model.published_prompt_price_microdollars_per_million_tokens,
        published_completion_price_microdollars_per_million_tokens=model.published_completion_price_microdollars_per_million_tokens,
        request_price_microdollars=model.request_price_microdollars,
    )


def _build_endpoints(models: dict[str, Model]) -> dict[str, ModelEndpoint]:
    endpoints: dict[str, ModelEndpoint] = {}
    for model in models.values():
        # Async media has provider-specific request shapes and fixed per-job
        # quotes. Its endpoints are registered explicitly by the media catalog;
        # synthesizing a token-priced chat endpoint here creates a duplicate
        # route with the wrong upstream model id.
        if model.id in META_MODEL_IDS or model.supports_video:
            continue
        provider = PROVIDERS[model.provider]
        if model.supports_rerank and not provider.supports_rerank:
            continue
        if model.prepaid_available and provider.slug in GATEWAY_PREPAID_PROVIDER_SLUGS:
            endpoint = _endpoint(model, usage_type="Credits")
            if model.supports_rerank:
                # Listed rerank routes state their modalities, as manifest-built
                # embedding routes do; listing consumers read them per route.
                endpoint = replace(endpoint, input_modalities=model.input_modalities)
            endpoints[endpoint.id] = endpoint
        if model.byok_available and provider.supports_byok and not model.supports_rerank:
            endpoint = _endpoint(model, usage_type="BYOK")
            endpoints[endpoint.id] = endpoint
    return endpoints


_INGEST_PATH = refreshed_data.DIRECTORY / "openrouter_snapshot.json"

_PROVIDER_MODELS_DIR = refreshed_data.PROVIDER_MODELS

logger = logging.getLogger(__name__)

# Provider/model pairs whose token-billed manifest row lacked a token price
# and got no route. Ingestion runs when the catalog is imported, before
# create_app starts Sentry, so it records them and create_app reports them.
_REFUSED_UNPRICED_ROWS: set[tuple[str, str]] = set()
_REPORTED_UNPRICED_ROWS: set[tuple[str, str]] = set()


def report_refused_manifest_rows() -> None:
    """Warn once per process about each refused row, after observability starts."""
    for provider, model in sorted(_REFUSED_UNPRICED_ROWS - _REPORTED_UNPRICED_ROWS):
        _REPORTED_UNPRICED_ROWS.add((provider, model))
        logger.warning(
            "catalog.unpriced_manifest_row_refused provider=%s model=%s", provider, model
        )


def _has_token_prices(raw_model: dict[str, Any]) -> bool:
    """Whether both token prices are exact, non-negative manifest integers."""
    for field in ("input_token_price_per_m", "output_token_price_per_m"):
        price = _provider_manifest_exact_integer(raw_model.get(field))
        if price is None or price < 0:
            return False
    return True

# Manifest-backed provider routes fail closed at manifest expiry without
# freezing unrelated catalog updates. The hourly authenticated discovery
# advances the deadline automatically.
_EXPIRING_PROVIDER_MANIFEST_SLUGS = EXPIRING_PROVIDER_MANIFEST_SLUGS
_TOOLCALL = "scaledown/toolcall"


def _scaledown_toolcall_manifest() -> dict[str, Any]:
    """Toolcall is a separate product with its own origin, canary and price clock."""
    path = _PROVIDER_MODELS_DIR / "scaledown_toolcall.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    rows = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return {}
    row = rows[0]
    if not (
        raw.get("provider") == "scaledown" and _provider_manifest_price_scale(raw) == 1
        and row.get("id") == _TOOLCALL and row.get("upstream_id") == "toolcall"
        and row.get("model_type") == "chat" and row.get("endpoints") == ["chat/completions"]
        and row.get("routable") is True and row.get("input_token_price_per_m") == 50_000
        and provider_manifest_price_profile_is_valid(row)
        and not {"fixed_request_price_microdollars", "fixed_output_price_microdollars"} & row.keys()
    ):
        return {}
    return raw


def provider_manifest_deadlines() -> dict[str, datetime]:
    """Each expiring provider manifest's deadline, read from the bundled files.

    A function of the files alone, not of any clock: the routing snapshot's
    publisher reads it to place its windows the same way in every process.
    """
    deadlines: dict[str, datetime] = {}
    for provider_slug in _EXPIRING_PROVIDER_MANIFEST_SLUGS:
        path = _PROVIDER_MODELS_DIR / f"{provider_slug}.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            deadlines[provider_slug] = _EXPIRED_PROVIDER_MANIFEST
            continue
        deadlines[provider_slug] = (
            _provider_manifest_valid_until(provider_slug, raw) or _EXPIRED_PROVIDER_MANIFEST
        )
    return deadlines


# Where a provider's prices are not in the one file named after it.
_PRICE_LIST_FILES = {"scaledown": ("scaledown", "scaledown_toolcall"), "stealth": ("onton",)}


def price_list_time(value: object) -> datetime | None:
    """The moment a price list gives for its last refresh, or None if it gives none."""
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return at.astimezone(UTC) if at.tzinfo is not None else None
    except (ValueError, OverflowError):  # OverflowError: year 1 or 9999, and not in UTC
        return None


def provider_manifest_refreshed_at(provider_slug: str) -> datetime | None:
    """When a live refresh last renewed this provider's bundled price list, if known.

    The oldest of its files counts: each one is refreshed by itself. A file
    without a usable time says nothing.
    """
    renewed = []
    for name in _PRICE_LIST_FILES.get(provider_slug, (provider_slug,)):
        try:
            raw = json.loads((_PROVIDER_MODELS_DIR / f"{name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        at = price_list_time(raw.get("generated_at")) if isinstance(raw, dict) else None
        if at is not None:
            renewed.append(at)
    return min(renewed, default=None)


def provider_manifest_model_deadlines() -> dict[tuple[str, str], datetime]:
    """Row-level price deadlines of the expiring manifests, by (provider, model).

    Like ``provider_manifest_deadlines``, a function of the bundled files
    alone: the routing snapshot's publisher places windows at these too.
    """
    deadlines: dict[tuple[str, str], datetime] = {}
    for provider_slug in _EXPIRING_PROVIDER_MANIFEST_SLUGS.union(ROW_ONLY_PRICE_DEADLINES):
        path = _PROVIDER_MODELS_DIR / f"{provider_slug}.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            continue  # The provider deadline already fails every route closed.
        for model_id, deadline in provider_manifest_row_pricing_deadlines(provider_slug, raw).items():
            deadlines[(provider_slug, model_id)] = deadline
    companion = _scaledown_toolcall_manifest()
    if companion:
        deadlines[("scaledown", _TOOLCALL)] = (
            _provider_manifest_valid_until("scaledown", companion) or _EXPIRED_PROVIDER_MANIFEST
        )
    return deadlines


def _apply_provider_manifest_expiry(
    endpoints: dict[str, ModelEndpoint],
) -> dict[str, ModelEndpoint]:
    """Attach the provider-scoped deadline to every manifest-backed route.

    Some media routes are installed statically after supplemental ingestion,
    so applying the policy at the final endpoint boundary is what guarantees
    chat, image, video, decide, Credits, and BYOK routes all fail closed
    together when the provider's manifest expires. A row's own published
    price deadline (a single model's promotion) ends that model's routes
    earlier, and only those.
    """
    deadlines = provider_manifest_deadlines()
    model_deadlines = provider_manifest_model_deadlines()

    def deadline_for(endpoint: ModelEndpoint) -> datetime:
        if endpoint.model_id in ROW_ONLY_PRICE_DEADLINES.get(endpoint.provider, ()):
            return model_deadlines.get((endpoint.provider, endpoint.model_id), _EXPIRED_PROVIDER_MANIFEST)
        deadline = deadlines[endpoint.provider]
        model_deadline = model_deadlines.get((endpoint.provider, endpoint.model_id))
        if (endpoint.provider, endpoint.model_id) == ("scaledown", _TOOLCALL):
            return model_deadline or _EXPIRED_PROVIDER_MANIFEST
        return deadline if model_deadline is None else min(deadline, model_deadline)

    return {
        endpoint_id: (
            replace(endpoint, catalog_valid_until=deadline_for(endpoint))
            if endpoint.provider in deadlines or endpoint.model_id in ROW_ONLY_PRICE_DEADLINES.get(endpoint.provider, ())
            else endpoint
        )
        for endpoint_id, endpoint in endpoints.items()
    }


# These providers publish authoritative model catalogs. Their generated
# manifests, rather than OpenRouter's provider inventory, determine which
# generic provider routes exist for both prepaid and BYOK. This prevents dark,
# dedicated-only, or retired model IDs from reappearing through the shared
# snapshot, while each hourly refresh can add a new route without a second
# hand-maintained Python allowlist.
_AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS = frozenset(
    {
        "meta",
        "cerebras",
        "chutes",
        "cloudflare-workers-ai",
        "crusoe",
        "deepseek",
        "anthropic",
        "baseten",
        "friendli",
        "google-ai-studio",
        "grok",
        "kimi",
        "novita",
        "near-ai",
        "phala",
        "telnyx",
        "tinfoil",
        "together",
        "wafer",
        "engy",
        "pearl",
        "confidential-ai",
        "scaledown",
        "stepfun",
        "relace",
        "recraft",
        "bfl",
        "decart",
        "fal",
        "nvidia-nim",
        "wandb",
        "nscale",
        "databricks",
        "zero-g",
        "azure",
        "scaleway",
        "regolo",
        "lyceum",
        "amazon-bedrock",
        "greenference",
        "hixtube",
        "muna",
        "negbeta",
        "general-reasoning",
        "onton",
        "particle",
        "primalabs",
        "liquid",
        "lyber",
        "doubleword",
        "hetzner",
        "lithosai",
        "heabsy",
        "lebrel",
        "openuncensored",
        "refuseless",
        "river",
        "subquadratic",
        "abliteration",
        "coralbricks",
        "boundless",
        "zro",
        "byteplus",
        "privatemode",
        "maple",
        "featherless",
        "sakana",
        "jina",
    }
)


def _authoritative_provider_model_ids(
    provider_slug: str, *, at: datetime | None = None,
) -> frozenset[str]:
    """Return fail-closed route model IDs for an authoritative manifest.

    Explicit embedding specs remain eligible alongside dynamically discovered
    embedding rows. A missing or malformed manifest therefore disables dynamic
    routes without accidentally disabling a separately verified static embedding.
    """
    allowed = {
        str(spec["id"])
        for spec in _EMBEDDING_SPECS
        if spec.get("provider") == provider_slug
        and not provider_model_retired(
            provider_slug, str(spec["id"]), str(spec.get("upstream_id") or spec["id"]), at=at,
        )
    }
    if provider_slug == "scaledown" and _scaledown_toolcall_manifest():
        allowed.add(_TOOLCALL)
    path = _PROVIDER_MODELS_DIR / f"{provider_slug}.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return frozenset(allowed)
    raw_models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(raw_models, list):
        return frozenset(allowed)
    for row in raw_models:
        if not isinstance(row, dict) or row.get("routable") is False:
            continue
        if row.get("model_type") not in (None, "chat", "image", "video", "embedding", "decision"):
            continue
        endpoint_types = {str(item) for item in (row.get("endpoints") or [])}
        if not endpoint_types.intersection({"chat/completions", "images", "videos", "embeddings", "decide"}):
            continue
        model_id = row.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        if provider_slug == "scaledown" and model_id == _TOOLCALL:
            continue
        upstream_id = str(row.get("upstream_id") or model_id)
        if provider_model_operator_held(provider_slug, model_id, upstream_id):
            continue
        if provider_model_retired(provider_slug, model_id, upstream_id, at=at):
            continue
        allowed.add(model_id)
    return frozenset(allowed)


_AUTHOR_TO_PROVIDER_SLUG: dict[str, str] = {
    "anthropic": "anthropic",
    "openai": "openai",
    # The local/test provider client uses the native Gemini API adapter, while
    # production routing remains endpoint-based and can still prefer Vertex.
    # Keep the model-level default on AI Studio so live local calls never fall
    # through to a synthetic response merely because Vertex is the publisher.
    "google": "google-ai-studio",
    "cerebras": "cerebras",
    "deepseek": "deepseek",
    "mistral": "mistral",
    "mistralai": "mistral",
    "moonshot": "kimi",
    "moonshotai": "kimi",
    "z-ai": "zai",
    "zhipu": "zai",
    "zhipuai": "zai",
    "fireworks": "fireworks",
    "x-ai": "grok",
    "xai": "grok",
    "xiaomi": "xiaomi",
    "phala": "phala",
    "zero-g": "zero-g",
    # Keep Meta Llama's primary TR route on Cerebras even when the
    # OpenRouter endpoint snapshot temporarily exposes only a different
    # host. Cerebras is one of TR's direct prepaid/BYOK providers and
    # the gateway can call this upstream model id directly.
    "meta-llama": "cerebras",
    # `qwen/*`, `minimax/*` etc. fall back to whichever endpoint
    # provider serves them — Novita / SiliconFlow and others host
    # open-weight variants, and the endpoint provider determines which
    # TR-keyed provider answers the call.
}

_PROVIDER_DEPRECATED_UPSTREAM_MODELS: dict[str, frozenset[str]] = {
    # Verified against authenticated catalogs and direct requests 2026-09-20.
    # Keep these provider-scoped, including aliases from stale snapshot rows.
    "morph": frozenset({
        "morph-qwen36-27b", "qwen/qwen3.6-27b",
        "morph-qwen35-397b", "qwen/qwen3.5-397b-a17b",
        "morph-minimax27-230b", "minimax/minimax-m2.7",
        "morph-minimax3-428b", "minimax/minimax-m3",
    }),
    "nextbit": frozenset({"mythomax:13b", "gryphe/mythomax-l2-13b"}),
    "inceptron": frozenset({"MiniMaxAI/MiniMax-M2.5", "minimax/minimax-m2.5"}),
    # Cloudflare's OpenAI-compatible endpoint serves Llama Guard 3 only for
    # non-streaming chat. The exact request used by provider rotation succeeds
    # with stream=false and returns HTTP 400 "Invalid input" with stream=true.
    # TrustedRouter's public chat surface currently has no endpoint-level
    # streaming capability flag, so advertising this route would knowingly
    # expose a broken streaming path. Quarantine only this provider/model pair
    # until that capability is represented and enforced end to end. Direct
    # verification on 2026-09-01 matched 72 synthetic failures and two organic
    # failures, with no successful routed samples.
    "cloudflare-workers-ai": frozenset(
        {
            "meta-llama/llama-guard-3-8b",
            "@cf/meta/llama-guard-3-8b",
        }
    ),
    # atlas-cloud (onboarded #244) advertises these openai/* models but its
    # router returns HTTP 400 "router not found" — 100% synthetic failure / 0
    # success as of 2026-07-20. Provider-scoped: the same model ids on
    # first-party OpenAI and other providers are unaffected, and atlas-cloud's
    # open-weight catalog plus the six openai models it actually serves
    # (gpt-4.1-mini, gpt-5.4-mini, gpt-5.5, gpt-5.6-luna, gpt-5.6-sol,
    # gpt-5.6-terra) remain routable.
    # Parasail retired Mistral Small 3.2 on 2026-07-24. The evidence is a
    # clean boundary rather than a failure rate: the route's last success was
    # 2026-07-24 08:16 UTC and EVERY subsequent probe (14 of them, through
    # 2026-07-26) returned an upstream 404. A model that works and then stops,
    # with no interleaving, is a retirement; a flaky one alternates.
    # Provider-scoped, and deliberately narrow: parasail's other routes are
    # healthy (gemma-3-27b-it 34/34, gpt-oss-120b 24/24,
    # llama-4-maverick 24/24), so this is one model going away, not a provider
    # outage.
    "parasail": frozenset(
        {
            "mistralai/mistral-small-3.2-24b-instruct",
            "mistral-small-3.2-24b-instruct",
        }
    ),
    "atlas-cloud": frozenset(
        {
            "openai/gpt-4.1",
            "gpt-4.1",
            "openai/gpt-4.1-nano",
            "gpt-4.1-nano",
            "openai/gpt-4o",
            "gpt-4o",
            "openai/gpt-4o-mini",
            "gpt-4o-mini",
            "openai/gpt-5",
            "gpt-5",
            "openai/gpt-5-chat",
            "gpt-5-chat",
            "openai/gpt-5-codex",
            "gpt-5-codex",
            "openai/gpt-5-mini",
            "gpt-5-mini",
            "openai/gpt-5-nano",
            "gpt-5-nano",
            "openai/gpt-5-pro",
            "gpt-5-pro",
            "openai/gpt-5.1",
            "gpt-5.1",
            "openai/gpt-5.1-chat",
            "gpt-5.1-chat",
            "openai/gpt-5.1-codex",
            "gpt-5.1-codex",
            "openai/gpt-5.1-codex-mini",
            "gpt-5.1-codex-mini",
            "openai/gpt-5.2",
            "gpt-5.2",
            "openai/gpt-5.2-chat",
            "gpt-5.2-chat",
            "openai/gpt-5.2-codex",
            "gpt-5.2-codex",
            # Confirmed 2026-07-26: 11/11 synthetic failures, HTTP 400
            # "router not found" — same phantom as its siblings. It was held
            # back from the original sweep because it had no samples yet.
            "openai/gpt-5.1-codex-max",
            "gpt-5.1-codex-max",
            "openai/gpt-5.3-codex",
            "gpt-5.3-codex",
            "openai/o1",
            "o1",
            "openai/o3",
            "o3",
            "openai/o3-mini",
            "o3-mini",
            "openai/o3-pro",
            "o3-pro",
            "openai/o4-mini",
            "o4-mini",
        }
    ),
    # Xiaomi retired the MiMo V2 family upstream on 2026-06-29; these manifest
    # rows are historical fallback metadata and have shown 100% probe failure
    # since 2026-06-29. Keep provider-scoped: V2.5 Xiaomi routes remain alive.
    "xiaomi": frozenset(
        {
            "xiaomi/mimo-v2-flash",
            "mimo-v2-flash",
            "xiaomi/mimo-v2-pro",
            "mimo-v2-pro",
        }
    ),
    # Nebius notified customers that these Token Factory model APIs / UI
    # entries will be disabled on 2026-06-22. This is provider-scoped:
    # equivalent model families on MiniMax, Kimi, Z.AI, Cerebras, etc. remain
    # routable if those providers still serve them. Drop both prepaid and BYOK
    # Nebius endpoints because the upstream model API itself is going away.
    "nebius": frozenset(
        {
            "deepseek-ai/DeepSeek-V3.2",
            "deepseek-ai/DeepSeek-V3.2-fast",
            "MiniMaxAI/MiniMax-M2.5-fast",
            "moonshotai/Kimi-K2.5",
            "moonshotai/Kimi-K2.5-fast",
            "openai/gpt-oss-120b-fast",
            "PrimeIntellect/INTELLECT-3",
            "Qwen/Qwen3-235B-A22B-Thinking-2507-fast",
            "Qwen/Qwen3-Next-80B-A3B-Thinking-fast",
            "Qwen/Qwen3.5-397B-A17B-fast",
            "zai-org/GLM-5",
        }
    ),
    # Tinfoil notified users that GLM 5.1 and Qwen3-VL-30B are deprecated on
    # 2026-06-22. Keep this provider-scoped: GLM 5.1 / Qwen routes on other
    # providers are unaffected, while Tinfoil callers should move to glm-5-2
    # and gemma4-31b respectively.
    "tinfoil": frozenset(
        {
            "z-ai/glm-5.1",
            "glm-5-1",
            "qwen/qwen3-vl-30b",
            "qwen/qwen3-vl-30b-a3b-instruct",
            "qwen3-vl-30b",
        }
    ),
    # Novita notified customers that these DeepSeek and Qwen model APIs retire
    # on 2026-07-01 00:00 UTC. Replacement routes are deepseek-v4-flash,
    # qwen3.6-27b, and qwen3.6-35b-a3b. This is provider-scoped: the same
    # model ids on other providers remain routable if those providers still
    # serve them.
    "novita": frozenset(
        {
            "deepseek/deepseek-r1-distill-qwen-14b",
            "deepseek/deepseek-r1-distill-qwen-32b",
            "qwen/qwen3-14b",
            "qwen/qwen3-30b-a3b",
            "qwen/qwen3-30b-a3b-instruct-2507",
            "qwen/qwen3-30b-a3b-thinking-2507",
            "qwen/qwen3-32b",
            "qwen/qwen3-8b",
            "qwen/qwen3-next-80b-a3b-thinking",
            "qwen/qwen3-vl-30b-a3b-thinking",
            "qwen/qwen3-vl-32b-instruct",
            "qwen/qwen3-vl-32b-thinking",
            "qwen/qwen3-vl-8b-instruct",
            "qwen/qwen3-vl-8b-thinking",
            # 100% MODEL_NOT_AVAILABLE-class probe failures since 2026-06-05.
            "baidu/ernie-4.5-vl-28b-a3b",
            # 100% MODEL_NOT_AVAILABLE-class probe failures since 2026-06-23.
            "meta-llama/llama-3-70b-instruct",
            # route-health first sweep 2026-07-18, 100% failure.
            "zai-org/glm-4.5",
            # route-health 2026-07-18, 100% failure, upstream 404.
            "elephant",
        }
    ),
    # Friendli notified customers that GLM-5 serverless Model APIs stop being
    # supported at 2026-07-03 00:00 UTC. Dedicated endpoints are unaffected, but
    # TrustedRouter's Friendli route is the serverless API, so remove only this
    # provider/model pair from routable candidates. Friendli also dropped
    # Llama 3.3 70B from serverless /models around 2026-06-26; it has shown
    # 100% probe failure since 2026-06-26.
    "friendli": frozenset(
        {
            "z-ai/glm-5",
            "zai-org/GLM-5",
            "meta-llama/llama-3.3-70b-instruct",
            "meta-llama-3.3-70b-instruct",
        }
    ),
    # Google retired the Gemini 3.1 Flash Lite preview id on 2026-07-09; the
    # direct Gemini preview route has shown 100% probe failure since then. GA
    # flash-lite routes on reseller providers are unaffected.
    "google-ai-studio": frozenset(
        {
            "google/gemini-3.1-flash-lite-preview",
            "gemini-3.1-flash-lite-preview",
            # route-health 2026-07-18, 100% failure, upstream 404.
            "google/gemma-3n-e4b-it",
            # Retired by Google 2026-07-26. These read as HTTP 429 on our
            # existing (grandfathered) AI Studio project, which looks like a
            # quota problem and counts against public leaderboard uptime. A
            # probe with a freshly-issued key returns the real cause:
            # 404 "no longer available to new users" / "no longer available".
            # The 429 was masking a deprecation, so rotating the key would not
            # have fixed these — only quarantining them does.
            "google/gemini-2.5-pro",
            "gemini-2.5-pro",
            "google/gemini-2.0-flash-001",
            "gemini-2.0-flash-001",
            "google/gemini-2.0-flash-lite-001",
            "gemini-2.0-flash-lite-001",
            # Verified with a newly uploaded BYOK key on 2026-07-28: the
            # generateContent API returns 404 "no longer available to new
            # users". Keep reseller and Vertex routes for this model intact.
            "google/gemini-2.5-flash-lite",
            "gemini-2.5-flash-lite",
        }
    ),
    "google-vertex": frozenset(
        {
            "google/gemini-3.1-flash-lite-preview",
            "gemini-3.1-flash-lite-preview",
        }
    ),
    # Makora's AMD Llama 3.3 70B FP8 KV row was added on 2026-07-03 but never
    # served a request; probes hang or 502, giving 100% failure since 2026-07-03.
    "makora": frozenset(
        {
            "amd/llama-3.3-70b-instruct-fp8-kv",
            "amd/Llama-3.3-70B-Instruct-FP8-KV",
            # route-health first sweep 2026-07-18, 100% failure.
            "qwen/qwen3.6-27b",
            "openai/gpt-oss-120b",
        }
    ),
    # These resellers list Claude ids their APIs do not actually serve: 100%
    # provider_error in synthetic probes since the first sample, verified
    # 2026-07-17. Anthropic-direct and Lightning routes are unaffected.
    "gmi": frozenset(
        {
            "anthropic/claude-fable-5",
            "anthropic/claude-sonnet-5",
            "anthropic/claude-opus-4.1",
            # route-health first sweep 2026-07-18, 100% failure.
            "x-ai/grok-4.5",
            "anthropic/claude-sonnet-4.5",
            "openai/gpt-5.6-luna",
            "qwen/qwen3.5-27b",
            "google/gemini-3-flash-preview",
        }
    ),
    "deepinfra": frozenset(
        {
            "anthropic/claude-fable-5",
            "anthropic/claude-sonnet-5",
            # route-health flag 2026-07-18 (post-first-sweep): 100% failure over 6 samples.
            "google/gemini-3.5-flash",
            # route-health first sweep 2026-07-18, 100% failure.
            "z-ai/glm-5.1",
            "moonshotai/kimi-k2.7-code",
            "qwen/qwen3-32b",
            # route-health 2026-07-18, 100% failure, upstream 404.
            "nousresearch/hermes-3-llama-3.1-70b",
        }
    ),
    "phala": frozenset(
        {
            "anthropic/claude-sonnet-5",
            "anthropic/claude-opus-4.1",
            # route-health first sweep 2026-07-18, 100% failure.
            "anthropic/claude-opus-4.8",
            "deepseek/deepseek-v4-pro",
        }
    ),
    # route-health first sweep 2026-07-18, 100% failure. These ids may be
    # remappable to newer upstream ids — revisit with per-provider manifest hooks.
    # route-health first sweep 2026-07-18, 100% failure.
    "lightning": frozenset(
        {
            "openai/gpt-5.6-sol",
            "openai/gpt-5.6-luna",
            "openai/gpt-4-turbo-preview",
            # route-health 2026-07-18, 100% failure, upstream provider_error
            # before Lightning attempted an upstream request.
            "openai/gpt-5",
            "openai/gpt-5-mini",
            "openai/o3",
            "openai/o3-mini",
            # Listed since 2026-10-04 but never served: since 2026-10-06 every
            # request returns HTTP 500 wrapping upstream 404 "page not found",
            # while the same key serves lightning-ai/glm-5.3. Re-admit only
            # after a paid canary passes.
            "lightning-ai/glm-5.3-flash",
        }
    ),
    # route-health first sweep 2026-07-18, 100% failure. These ids may be
    # remappable to newer upstream ids — revisit with per-provider manifest hooks.
    "kimi": frozenset(
        {
            "moonshotai/kimi-k2",
            "moonshotai/kimi-k2-0905",
            # route-health 2026-07-18, 100% failure, upstream 404.
            "moonshotai/kimi-k2-thinking",
        }
    ),
    # route-health first sweep 2026-07-18, 100% failure.
    "openai": frozenset(
        {
            "openai/gpt-4-turbo-preview",
            "openai/gpt-5.2-chat",
        }
    ),
    # route-health first sweep 2026-07-18, 100% failure.
    "mistral": frozenset(
        {
            "mistralai/mistral-small-24b-instruct-2501",
            # route-health 2026-07-18, 100% failure, upstream 404.
            "mistralai/mixtral-8x22b-instruct",
        }
    ),
    # route-health first sweep 2026-07-18, 100% failure.
    "deepseek": frozenset(
        {
            "deepseek/deepseek-v3.1-terminus",
            # route-health 2026-07-18, 100% failure, upstream 400.
            "deepseek/deepseek-v3.2-exp",
            "deepseek/deepseek-chat-v3-0324",
            "deepseek/deepseek-r1-distill-llama-70b",
            "deepseek/deepseek-r1-0528",
        }
    ),
}


def _is_provider_deprecated_model(
    provider_slug: str,
    model_id: str,
    upstream_id: str | None,
    *,
    at: datetime | None = None,
) -> bool:
    if provider_model_retired(provider_slug, model_id, upstream_id, at=at):
        return True
    deprecated = _PROVIDER_DEPRECATED_UPSTREAM_MODELS.get(provider_slug)
    if not deprecated:
        return False
    return model_id in deprecated or (upstream_id is not None and upstream_id in deprecated)


def _author_provider(model_id: str, endpoints: list[dict[str, Any]]) -> str | None:
    author = model_id.split("/", 1)[0].lower()
    if author in _AUTHOR_TO_PROVIDER_SLUG:
        return _AUTHOR_TO_PROVIDER_SLUG[author]
    if endpoints:
        slug = endpoints[0].get("tr_provider_slug")
        if isinstance(slug, str) and slug in PROVIDERS:
            return slug
    return None


def _context_window(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


@dataclass(frozen=True)
class _NativeEndpointCapabilities:
    parameters: tuple[str, ...]
    exhaustive: bool


def _native_endpoint_capabilities() -> dict[tuple[str, str], _NativeEndpointCapabilities]:
    """Explicit native parameter declarations outrank a reseller's endpoint feed.

    Feature-only manifests are partial evidence, not exhaustive declarations,
    so they add to, rather than replace, snapshot capabilities.
    """
    capabilities: dict[tuple[str, str], _NativeEndpointCapabilities] = {}
    for path in _PROVIDER_MODELS_DIR.glob("*.json"):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict) or not isinstance(raw.get("provider"), str):
            continue
        rows = raw.get("models")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            if row.get("routable") is False:
                continue
            parameters = row.get("supported_parameters")
            exhaustive = bool(
                isinstance(parameters, list) and parameters
                and all(isinstance(p, str) and p.strip() for p in parameters)
            )
            # Without an exhaustive array, retain only positive declarations;
            # the route builder supplies its own chat/embedding defaults.
            declared = manifest_supported_parameters(row, supports_chat=exhaustive)
            if declared:
                capabilities[(raw["provider"], row["id"])] = _NativeEndpointCapabilities(
                    declared, exhaustive=exhaustive,
                )
    return capabilities


def _api_reported_context_windows() -> dict[tuple[str, str], int]:
    """Windows that a provider's own model API reported for its routes.

    A refresh marks a window it read from the provider's live model listing with
    context_length_source "api". Hand-entered and documentation-derived windows
    carry no source and are not returned.
    """
    windows: dict[tuple[str, str], int] = {}
    for path in _PROVIDER_MODELS_DIR.glob("*.json"):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict) or not isinstance(raw.get("provider"), str):
            continue
        rows = raw.get("models")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            if row.get("routable") is False or row.get("context_length_source") != "api":
                continue
            window = _context_window(row.get("context_length"))
            if window:
                windows[(raw["provider"], row["id"])] = window
    return windows


def _ingested_models_and_endpoints(
    *, at: datetime | None = None,
) -> tuple[dict[str, Model], dict[str, ModelEndpoint]]:
    """Read the OpenRouter snapshot and return (models, endpoints) dicts.
    Pricing is run through `_customer_price_from_dollars_per_token` so the
    catalog uniformly applies the cost+5.5% / $0.01/M-floor formula."""
    if not _INGEST_PATH.exists():
        return {}, {}
    snapshot = json.loads(_INGEST_PATH.read_text(encoding="utf-8"))
    raw_models = snapshot.get("models")
    if not isinstance(raw_models, list):
        return {}, {}

    models: dict[str, Model] = {}
    endpoints: dict[str, ModelEndpoint] = {}
    native_capabilities = _native_endpoint_capabilities()
    api_windows = _api_reported_context_windows()

    def endpoint_capabilities(
        slug: str, model_id: str, row: dict[str, Any], *, include_partial: bool = True,
    ) -> tuple[str, ...]:
        native = native_capabilities.get((slug, model_id))
        if native is not None and native.exhaustive:
            return native.parameters
        return union_supported_parameters(
            manifest_supported_parameters(row),
            native.parameters if native is not None and include_partial else (),
        )

    for raw_model in merge_openrouter_model_rows(raw_models):
        model_id = raw_model.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        # Neither a stale snapshot nor a third-party listing can publish
        # preview identities. Only the checked native manifest below can.
        if model_id.startswith("onton/") or model_id in {STEALTH_ELIZA_QUARK, STEALTH_RED_DOLPHIN}:
            continue
        raw_endpoints = [e for e in (raw_model.get("endpoints") or []) if isinstance(e, dict)]
        if not raw_endpoints:
            continue
        publisher = _author_provider(model_id, raw_endpoints)
        if publisher is None:
            continue

        per_endpoint_prices: list[tuple[int, int, tuple[PriceTier, ...], str, dict[str, Any]]] = []
        for raw_ep in raw_endpoints:
            slug = raw_ep.get("tr_provider_slug")
            if not isinstance(slug, str) or slug not in PROVIDERS:
                continue
            if slug in {"onton", "stealth"}:
                continue
            if model_id in {_TOOLCALL, "google/gemini-decision-1"}:
                continue
            upstream_id = str(raw_ep.get("model_id") or model_id)
            if _is_provider_deprecated_model(slug, model_id, upstream_id, at=at):
                continue
            pricing = raw_ep.get("pricing") or {}
            prompt_price, _, _ = _customer_price_from_dollars_per_token(
                str(pricing.get("prompt") or "0")
            )
            completion_price, _, _ = _customer_price_from_dollars_per_token(
                str(pricing.get("completion") or "0")
            )
            # Cached input rate — Anthropic / OpenAI / DeepSeek / Z.AI
            # / Kimi / Novita / Venice all expose this; OR snapshot
            # uses `input_cache_read` as the field name.
            cached_price = _optional_customer_price_from_dollars_per_token(
                pricing.get("input_cache_read")
            )
            # Tier-aware pricing: read multi-tier from snapshot if present;
            # otherwise synthesize a single-tier list from the headline rate.
            try:
                tiers = _read_pricing_tiers(pricing, "prompt") or _flat_tier(
                    prompt_price, completion_price, prompt_cached=cached_price
                )
            except ValueError:
                # A malformed tiered snapshot must not collapse to its cheaper
                # low-context headline rate.
                continue
            per_endpoint_prices.append((prompt_price, completion_price, tiers, slug, raw_ep))

        if not per_endpoint_prices:
            continue

        # Model-level price = cheapest endpoint headline, so /v1/models
        # top-level `pricing.prompt` doesn't lie when multiple providers
        # serve the same model at different tiers.
        cheapest_prompt = min(p for p, _c, _t, _s, _e in per_endpoint_prices)
        cheapest_completion = min(c for _p, c, _t, _s, _e in per_endpoint_prices)
        # Tier list belongs to the cheapest endpoint (matches the
        # headline rate above).
        cheapest_tiers = next(t for p, _c, t, _s, _e in per_endpoint_prices if p == cheapest_prompt)

        # The maker's own model API is the authority on its route's window.
        # When the model's maker serves it on a route this snapshot lists and
        # its API reported that route's window, advertise it: OpenRouter lists
        # MiniMax's own MiniMax-M3 endpoint at 524288, and MiniMax's /v1/models
        # reports 1000000.
        context_length = 0
        maker = maker_provider_slug(model_id)
        if maker is not None and any(slug == maker for _p, _c, _t, slug, _e in per_endpoint_prices):
            context_length = api_windows.get((maker, model_id), 0)
        # Otherwise advertise a window the publisher serves (#966): resellers
        # report 1310720 for z-ai/glm-5.3-flash, but Z.AI's own endpoint says
        # 1048576. top_provider is a ranking, not a capability summary: on
        # 2026-09-10 glm-5.2 flapped to 202752 (Ambient) and 1024000
        # (StreamLake) while Z.AI still reported 1048576. Prefer the largest
        # positive publisher endpoint window, then top_provider, then the
        # historical max fallback.
        if not context_length:
            context_length = max(
                (
                    _context_window(ep.get("context_length"))
                    for ep in raw_endpoints
                    if ep.get("tr_provider_slug") == publisher
                ),
                default=0,
            )
        top_provider = raw_model.get("top_provider")
        if not isinstance(top_provider, dict):
            top_provider = {}
        if not context_length:
            context_length = _context_window(top_provider.get("context_length"))
        if not context_length:
            ctx_candidates = [
                _context_window(raw_model.get("context_length")),
                *(
                    _context_window(ep.get("context_length"))
                    for _p, _c, _t, _s, ep in per_endpoint_prices
                ),
            ]
            context_length = max(ctx_candidates) or 0

        # Anthropic-native `/v1/messages` is only available for models
        # Anthropic actually serves; for everything else, /v1/messages is
        # not supported even if Claude-on-OpenRouter etc. exist. Drive
        # the supports_messages flag off the publisher.
        supports_messages = publisher == "anthropic"
        architecture = raw_model.get("architecture")
        if not isinstance(architecture, dict):
            architecture = {}
        # _build_endpoints also uses this model to seed publisher routes absent
        # from either feed. Do not leak a host's partial native declarations to
        # those synthetic routes. They belong on that host's endpoints below;
        # public model discovery unions the actual routes when publishing.
        supported_parameters = union_supported_parameters(
            *(
                endpoint_capabilities(slug, model_id, raw_ep, include_partial=False)
                for _p, _c, _t, slug, raw_ep in per_endpoint_prices
            )
        )
        prepaid_available = any(
            slug in GATEWAY_PREPAID_PROVIDER_SLUGS for _p, _c, _t, slug, _ep in per_endpoint_prices
        )
        models[model_id] = Model(
            id=model_id,
            name=str(raw_model.get("name") or model_id),
            provider=publisher,
            context_length=context_length,
            supports_chat=True,
            supports_messages=supports_messages,
            supported_parameters=supported_parameters,
            input_modalities=_modalities(
                architecture.get("input_modalities"),
                default=("text",),
            ),
            output_modalities=_modalities(
                architecture.get("output_modalities"),
                default=("text",),
            ),
            prepaid_available=prepaid_available,
            byok_available=any(
                PROVIDERS[slug].supports_byok for _p, _c, _t, slug, _ep in per_endpoint_prices
            ),
            prompt_price_microdollars_per_million_tokens=cheapest_prompt,
            completion_price_microdollars_per_million_tokens=cheapest_completion,
            published_prompt_price_microdollars_per_million_tokens=cheapest_prompt,
            published_completion_price_microdollars_per_million_tokens=cheapest_completion,
            price_tiers=cheapest_tiers,
            published_price_tiers=cheapest_tiers,
            max_completion_tokens=_as_positive_int(top_provider.get("max_completion_tokens")) or None,
        )

        for prompt_price, completion_price, tiers, slug, raw_ep in per_endpoint_prices:
            upstream_id = str(raw_ep.get("model_id") or model_id)
            host_window = api_windows.get((slug, model_id), 0) or _context_window(
                raw_ep.get("context_length")
            )
            # A model-wide architecture is not proof that each host accepts
            # images. Keep missing endpoint declarations conservative.
            if slug in GATEWAY_PREPAID_PROVIDER_SLUGS:
                credits_id = f"{model_id}@{slug}/prepaid"
                endpoints[credits_id] = ModelEndpoint(
                    id=credits_id,
                    model_id=model_id,
                    provider=slug,
                    usage_type="Credits",
                    upstream_id=upstream_id,
                    supported_parameters=endpoint_capabilities(slug, model_id, raw_ep),
                    context_length=host_window,
                    max_completion_tokens=_as_positive_int(raw_ep.get("max_completion_tokens")) or None,
                    input_modalities=_modalities(
                        raw_ep.get("input_modalities"),
                        default=("text",),
                    ),
                    prompt_price_microdollars_per_million_tokens=prompt_price,
                    completion_price_microdollars_per_million_tokens=completion_price,
                    published_prompt_price_microdollars_per_million_tokens=prompt_price,
                    published_completion_price_microdollars_per_million_tokens=completion_price,
                    price_tiers=tiers,
                    published_price_tiers=tiers,
                )
            if PROVIDERS[slug].supports_byok:
                byok_id = f"{model_id}@{slug}/byok"
                endpoints[byok_id] = ModelEndpoint(
                    id=byok_id,
                    model_id=model_id,
                    provider=slug,
                    usage_type="BYOK",
                    upstream_id=upstream_id,
                    supported_parameters=endpoint_capabilities(slug, model_id, raw_ep),
                    context_length=host_window,
                    max_completion_tokens=_as_positive_int(raw_ep.get("max_completion_tokens")) or None,
                    input_modalities=_modalities(
                        raw_ep.get("input_modalities"),
                        default=("text",),
                    ),
                    prompt_price_microdollars_per_million_tokens=prompt_price,
                    completion_price_microdollars_per_million_tokens=completion_price,
                    published_prompt_price_microdollars_per_million_tokens=prompt_price,
                    published_completion_price_microdollars_per_million_tokens=completion_price,
                    price_tiers=tiers,
                    published_price_tiers=tiers,
                )

    return models, endpoints


def _retained_chat_tariff(row: dict[str, Any]) -> bool:
    """Only an upstream delisting with its last complete chat tariff, not a discovery or hold row."""
    since = row.get("missing_since")
    if row.get("routable_reason") != "delisted-upstream" or not isinstance(since, str):
        return False
    try:
        if date.fromisoformat(since).isoformat() != since:
            return False
    except ValueError:
        return False
    return (
        row.get("model_type") == "chat"
        and row.get("endpoints") == ["chat/completions"]
        and isinstance(row.get("upstream_id"), str)
        and bool(row["upstream_id"].strip())
        and provider_manifest_price_profile_is_valid(row)
    )


# Holds placed on a row that was serving, each of which leaves its tariff in
# place. Rows waiting for a price, operator holds and unknown reasons are absent.
_HELD_CHAT_REASONS = frozenset({
    "provider-canary-failed", "provider-route-unserved", "provider-route-unavailable",
    "provider-access-unavailable", "awaiting-canary", "delisted-upstream", "upstream-revision-unconfirmed",
})


# What refreshes write on rows OPERATOR_HELD_PROVIDER_MODELS names, beyond those.
_LISTED_HOLD_REASONS = _HELD_CHAT_REASONS | {
    "provider-model-not-found", "provider-alias-unavailable", "provider-geographic-restriction",
}


def _numbers_are_readable(row: dict[str, Any]) -> bool:
    """No number in row, however it is written, that is infinite (how JSON
    1e309 reads), NaN or past 64 bits. The catalog's parsers raise on the first
    two, which stops startup. A loop, so deep nesting cannot raise either."""
    pending: list[object] = [row]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, int | float | str):
            number: int | float
            try:
                # An integer stays one: a float cannot tell 2**63 - 1 from 2**63.
                number = value if isinstance(value, int | float) else int(value)
            except ValueError:
                try:
                    number = float(value)
                except ValueError:  # a string that is not a number
                    continue
            if not abs(number) < 2**63:  # false for NaN too
                return False
    return True


def _held_chat_tariff(row: dict[str, Any], *, operator_listed: bool = False) -> bool:
    """A held chat row that can finish requests authorized before the hold.

    operator_listed is a row OPERATOR_HELD_PROVIDER_MODELS names. That hold is
    ours and starts with a deploy, so the provider's row may still be routable.
    Such a row has no hold reason; one that gives a reason must give a known one.

    The refresh can reprice a held row, and most carry no missing_since, so
    nothing here says which price an earlier request was authorized at. The
    caller must not bill from this tariff unless the request shows that it was
    (see HELD_CHAT_SETTLEMENT_ROUTES). A delisting always records its date, so
    one without a valid date is refused; the other holds may record none, and
    none is assumed.
    """
    reason, endpoints, since = row.get("routable_reason"), row.get("endpoints"), row.get("missing_since")
    if not isinstance(endpoints, list):
        return False
    live = operator_listed and row.get("routable", True) is True and reason is None
    known = _LISTED_HOLD_REASONS if operator_listed else _HELD_CHAT_REASONS
    held = row.get("routable") is False and isinstance(reason, str) and reason in known
    if not (live or held) or not _numbers_are_readable(row):
        return False
    if since is not None or reason == "delisted-upstream":
        try:
            if not isinstance(since, str) or date.fromisoformat(since).isoformat() != since:
                return False
        except ValueError:
            return False
    return (
        row.get("model_type") == "chat"
        and all(isinstance(item, str) and item.strip() for item in endpoints)
        and "chat/completions" in endpoints
        and isinstance(row.get("upstream_id"), str)
        and bool(row["upstream_id"].strip())
        and provider_manifest_price_profile_is_valid(row)
    )


def _decision_row_as_sold(row: dict[str, Any]) -> dict[str, Any] | None:
    """A held decision row at the prices kept for settlement, or None if it has none."""
    old_prices = row.get("settlement_prices")
    if (
        row.get("routable") is not False
        or row.get("model_type") != "decision"
        or not isinstance(old_prices, dict)
        or set(old_prices) != {"input_token_price_per_m", "output_token_price_per_m"}
    ):
        return None
    return {
        **row, **old_prices, "routable": True,
        "decision_contract_hold": None, "decision_image_input_price_per_m": None,
    }


def _stopped_selling_before_retirement(route: tuple[str, str, str], row: dict[str, Any]) -> bool:
    if row.get("routable") is not False:
        return False
    if row.get("routable_reason") == "price-unavailable":
        # The refresh leaves a price on such a row only once its route has retired.
        return False
    if row.get("routable_reason") != "delisted-upstream":
        return True
    try:
        gone = date.fromisoformat(str(row.get("missing_since")))
    except ValueError:
        return False
    return not provider_model_retired(*route, at=datetime.combine(gone, time.max, tzinfo=UTC))


def _as_before_retirement(
    provider_slug: str, row: dict[str, Any], *, ended_by: datetime, held: bool | None = None,
) -> dict[str, Any] | None:
    """A manifest row whose route had retired by then, as it was while sold, else
    None. Its provider delists it soon after the date, which changes no price
    that it was sold at. A row that the parsers would raise on is left out.

    held, unless None, takes only the rows that no longer sold when the date came
    (True), or only the others (False)."""
    model_id = row.get("id")
    if not isinstance(model_id, str) or not isinstance(row.get("endpoints"), list) or not _numbers_are_readable(row):
        return None
    route = (provider_slug, model_id, str(row.get("upstream_id") or model_id))
    if not provider_model_retired(*route, at=ended_by):
        return None
    if held is not None and held is not _stopped_selling_before_retirement(route, row):
        return None
    return _decision_row_as_sold(row) or {**row, "routable": True, "routable_reason": None}


def _supplemental_provider_models_and_endpoints(
    *, at: datetime | None = None, held_decisions_only: bool = False, ended_by: datetime | None = None,
    ended_held: bool | None = None,
    delisted: dict[str, tuple[Model, ModelEndpoint]] | None = None,
    held: dict[str, tuple[Model, ModelEndpoint]] | None = None,
) -> tuple[
    dict[str, Model], dict[str, ModelEndpoint]
]:
    """With ended_by, only the routes that had retired by then, as they were sold
    (ended_held: see _as_before_retirement).

    Read provider-native model manifests for providers whose live API
    lists more routes than OpenRouter's endpoint feed. These manifests
    preserve exact upstream model IDs and authoritative downstream prices, so
    the control plane can authorize routes the attested gateway can actually
    call and bill. Meta Muse uses Meta's direct Standard-tier API.

    Novita, Nebius, MiniMax, Crusoe, Cerebras, Google, Fireworks, DeepInfra,
    Moonshot/Kimi, and Z.AI currently use this path because their
    live `/models` feeds expose working provider-direct routes before
    OpenRouter's public endpoint catalog catches up. Anthropic uses it for
    Claude Opus 4.8, which shipped after the snapshot — the attested gateway
    maps `anthropic/claude-opus-4.8` -> `claude-opus-4-8` algorithmically
    (internal/llm/anthropic.go), so the route works with no enclave change.
    """
    models: dict[str, Model] = {}
    endpoints: dict[str, ModelEndpoint] = {}
    for feed in (
        "abliterate",
        "abliteration",
        "decisionmodelsio",
        "decisionmodelsio-eu",
        "novita",
        "nebius",
        "minimax",
        "anthropic",
        "cerebras",
        "google-ai-studio",
        "google-vertex",
        "fireworks",
        "deepinfra",
        "cohere",
        "deepseek",
        "grok",
        "gmi",
        "lightning",
        "mistral",
        "openai",
        "together",
        "phala",
        "siliconflow",
        "venice",
        "parasail",
        "friendli",
        "baseten",
        "telnyx",
        "thinkingmachines",
        "wafer",
        "crusoe",
        "makora",
        "chutes",
        "digitalocean",
        "cloudflare-workers-ai",
        "inceptron",
        "morph",
        "atlas-cloud",
        "streamlake",
        "neurometric",
        "engy",
        "pearl",
        "confidential-ai",
        "scaledown",
        "scaledown_toolcall",
        "stepfun",
        "relace",
        "recraft",
        "bfl",
        "decart",
        "nvidia-nim",
        "wandb",
        "nscale",
        "databricks",
        "zero-g",
        "kimi",
        "zai",
        "tinfoil",
        "near-ai",
        "xiaomi",
        "alibaba",
        "azure",
        "upstage",
        "sail-research",
        "reka",
        "nextbit",
        "nextbit-eu",
        "akashml",
        "mancer",
        "aion-labs",
        "sambanova",
        "arcee",
        "perceptron-inc",
        "io-net",
        "tencent",
        "scaleway",
        "regolo",
        "lyceum",
        "amazon-bedrock",
        "greenference",
        "hixtube",
        "muna",
        "negbeta",
        "general-reasoning",
        "onton",
        "particle",
        "primalabs",
        "liquid",
        "lyber",
        "doubleword",
        "hetzner",
        "lithosai",
        "heabsy",
        "lebrel",
        "openuncensored",
        "refuseless",
        "river",
        "subquadratic",
        "coralbricks",
        "boundless",
        "zro",
        "byteplus",
        "privatemode",
        "maple",
        "featherless",
        "sakana",
        "perplexity",
        "krea",
        "fal",
        "meta",
    ):
        provider_slug = "scaledown" if feed == "scaledown_toolcall" else feed
        if held_decisions_only and provider_slug not in {"decisionmodelsio", "decisionmodelsio-eu"}:
            continue
        path = _PROVIDER_MODELS_DIR / f"{feed}.json"
        if not path.exists() or provider_slug not in PROVIDERS:
            continue
        raw = _scaledown_toolcall_manifest() if feed == "scaledown_toolcall" else json.loads(path.read_text(encoding="utf-8"))
        raw_models = raw.get("models")
        if not isinstance(raw_models, list):
            continue
        catalog_valid_until = _provider_manifest_valid_until(provider_slug, raw)
        if feed == "onton":
            provider_slug = "stealth"
        provider = PROVIDERS[provider_slug]
        price_scale = _provider_manifest_price_scale(raw)
        for raw_model in raw_models:
            if not isinstance(raw_model, dict):
                continue
            if ended_by is not None:
                raw_model = _as_before_retirement(provider_slug, raw_model, ended_by=ended_by, held=ended_held)
                if raw_model is None:
                    continue
            if held_decisions_only:
                # Separate settlement-only inventory. A failed canary or new
                # billing contract must not strand already-authorized calls.
                raw_model = _decision_row_as_sold(raw_model)
                if raw_model is None:
                    continue
            # Use the same tariff parser on both sides of a rolling delisting.
            # Archived routes never contribute to the public models or endpoints.
            # An operator's listed hold archives the row too. The listing itself
            # is the test: provider_model_operator_held also matches routes that
            # were never served.
            operator_listed = isinstance(raw_model.get("id"), str) and (
                (provider_slug, raw_model["id"]) in provider_contracts.OPERATOR_HELD_PROVIDER_MODELS
            )
            archive = ended_by is None and (operator_listed or raw_model.get("routable") is False)
            archived_routes = None
            if archive and provider_slug in GATEWAY_PREPAID_PROVIDER_SLUGS:
                if not operator_listed and _retained_chat_tariff(raw_model):
                    archived_routes = delisted
                elif _held_chat_tariff(raw_model, operator_listed=operator_listed):
                    archived_routes = held
            if archive and archived_routes is None:
                continue
            model_id = raw_model.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue
            if model_id == _TOOLCALL and feed != "scaledown_toolcall":
                continue
            upstream_id = raw_model.get("upstream_id")
            if not isinstance(upstream_id, str) or not upstream_id:
                upstream_id = model_id
            if provider_slug == "fireworks" and (model_id in FIREWORKS_NATIVE_PROTOCOLS or
                    any(upstream_id == native for native, _ in FIREWORKS_NATIVE_PROTOCOLS.values())):
                expected = FIREWORKS_NATIVE_PROTOCOLS.get(model_id)
                if expected is None or expected[0] != upstream_id or raw_model.get("endpoints") != [expected[1]] or raw_model.get("model_type") != {"embeddings": "embedding", "rerank": "rerank", "decide": "decision"}[expected[1]]:
                    continue
            if feed == "general-reasoning" and (
                raw_model.get("model_type") != "chat" or raw_model.get("endpoints") != ["chat/completions"]
                or raw_model.get("input_modalities") != ["text"] or raw_model.get("output_modalities") != ["text"]
                or raw_model.get("supported_features") != ["chat", "completion"]
                or raw_model.get("routable") is not True or manifest_supported_parameters(raw_model) != ("max_tokens",)
            ):
                continue
            if feed != "onton" and (
                model_id.startswith("onton/") or model_id in {STEALTH_ELIZA_QUARK, STEALTH_RED_DOLPHIN}
            ):
                continue
            if feed == "onton" and (
                provider_model_operator_held(feed, model_id, upstream_id)
                or _is_provider_deprecated_model(feed, model_id, upstream_id, at=at)
                or not onton_intro_price_is_valid(raw_model)
                or raw_model.get("endpoints") != ["chat/completions"]
                or raw_model.get("input_modalities") != ["text"]
                or raw_model.get("output_modalities") != ["text"]
                or raw_model.get("supported_features") != ["chat", "completion"]
                or raw_model.get("routable") is not True or raw_model.get("lifecycle_status") != "active"
                or manifest_supported_parameters(raw_model) != ("max_tokens",)
            ):
                continue
            if feed == "onton":
                # Do not carry native IDs, display names or release links into
                # endpoints, authorization metadata or public model pages.
                model_id = upstream_id = STEALTH_ELIZA_QUARK
                raw_model = {**raw_model, "display_name": "Eliza Quark", "documentation": None}
            if feed == "cohere" and (upstream_id not in COHERE_COMMAND_NATIVE
                                     or model_id != "cohere/" + upstream_id
                                     or raw_model.get("endpoints") != ["chat/completions"]
                                     or raw_model.get("model_type") != "chat"):
                continue
            if not operator_listed and provider_model_operator_held(provider_slug, model_id, upstream_id):
                continue
            if _is_provider_deprecated_model(provider_slug, model_id, upstream_id, at=at):
                continue
            if raw_model.get("model_type") not in (None, "chat", "image", "embedding", "decision", "video"):
                continue
            endpoint_types = {str(item) for item in (raw_model.get("endpoints") or [])}
            if model_id in GOOGLE_SQUARE_IMAGES or f"google/{upstream_id}" in GOOGLE_SQUARE_IMAGES:
                if not (model_id in GOOGLE_SQUARE_IMAGES and provider_slug == "google-ai-studio"
                        and upstream_id == model_id.removeprefix("google/")
                        and raw_model.get("model_type") == "chat" and endpoint_types == {"images"}):
                    continue
            if model_id in OPENAI_IMAGE_26 and not (
                provider_slug == "openai" and upstream_id == model_id.removeprefix("openai/")
                and raw_model.get("model_type") == "image" and endpoint_types == {"images"}
            ):
                continue
            if not endpoint_types.intersection({"chat/completions", "images", "embeddings", "decide", "videos"}):
                continue
            token_video = raw_model.get("model_type") == "video"
            hub_media = tencent_media.METERED.get(model_id)
            if hub_media is not None:
                kind = "video" if hub_media.seconds else "image"
                if (
                    provider_slug != "tencent" or model_id != f"tencent/{upstream_id}"
                    or raw_model.get("model_type") != kind or endpoint_types != {kind + "s"}
                    or raw_model.get("billing_unit") != "output_tokens" or "price_tiers" in raw_model
                    or raw_model.get("input_token_price_per_m") != 0
                    or raw_model.get("output_token_price_per_m") != tencent_media.RATE
                    or raw_model.get("max_output_tokens") != hub_media.limit
                    or (token_video and raw_model.get("output_token_price_per_m_by_resolution")
                        != {hub_media.resolution: tencent_media.RATE})
                ):
                    continue
            elif token_video and (
                provider_slug != "byteplus" or endpoint_types != {"videos"}
                or raw_model.get("billing_unit") != "output_tokens"
                or model_id not in {"bytedance/seedance-2.5", "bytedance/seedance-2.0", "bytedance/seedance-2.0-fast"}
            ):
                continue
            embedding = raw_model.get("model_type") == "embedding"
            decision = raw_model.get("model_type") == "decision"
            native_route = (provider_slug, upstream_id)
            system_one = SYSTEM_ONE_ROUTES.get(model_id) == native_route
            rune = system_one and model_id == "fireworks/rune"
            if (model_id in SYSTEM_ONE_ROUTES or native_route in SYSTEM_ONE_ROUTES.values()) and not (decision and system_one):
                continue
            if upstream_id in DEEPINFRA_DECISIONS.values() and not (decision and system_one):
                continue
            if model_id == "google/gemini-decision-1" and not (decision and provider_slug == "google-ai-studio"):
                continue
            # Clef's hosted decision protocol is not chat. A generic /models
            # listing must not inherit Regolo's adapter or regional admission.
            if model_id == "cloudflare/clef-flash" and not decision:
                continue
            # Likewise Baseten's System One models: a stale or regenerated
            # chat row must never send them to chat completions.
            if not decision and (
                model_id.startswith(BASETEN_SYSTEMONE_PREFIX) or upstream_id.startswith(BASETEN_SYSTEMONE_PREFIX)
            ):
                continue
            # Decision Models serves nothing else.
            if provider_slug in DECISION_MODELS_PROVIDERS and not decision:
                continue
            if decision and (
                not (
                    (provider_slug in DECISION_MODELS_PROVIDERS and model_id == decision_models_id(provider_slug, upstream_id))
                    or (provider_slug == "regolo" and model_id == "cloudflare/clef-flash" and upstream_id == "clef-flash")
                    or (provider_slug == "google-ai-studio" and model_id == "google/gemini-decision-1" and upstream_id == "gemini-decision-1")
                    or (provider_slug == "baseten" and baseten_systemone_model_reviewed(model_id, upstream_id))
                    or system_one
                )
                or not decision_manifest_price_is_valid(raw_model)
            ):
                continue
            if embedding and (not provider.supports_embeddings or endpoint_types != {"embeddings"}):
                continue
            if model_id == PHALA_QWEN_EMBED or (provider_slug == "phala" and embedding):
                if not (
                    embedding and provider_slug == "phala" and model_id == PHALA_QWEN_EMBED
                    and upstream_id == PHALA_QWEN_NATIVE and raw_model.get("input_modalities") == ["text"]
                    and raw_model.get("output_modalities") == ["embeddings"]
                    and raw_model.get("provider_route_class") == "aci_embedding"
                    and raw_model.get("context_length") == 32768
                ):
                    continue
            # These providers bill per generated image, through a fixed hold.
            fixed_price_image = (
                raw_model.get("model_type") == "image" and model_id not in OPENAI_IMAGE_MODEL_IDS and hub_media is None
            )
            # Every other route is billed by tokens. A missing token price
            # would parse as zero and bill at the customer floor, or at zero
            # for pass-through retail prices, so the row gets no route.
            if not fixed_price_image and not _has_token_prices(raw_model):
                _REFUSED_UNPRICED_ROWS.add((provider_slug, model_id))
                continue

            prompt_cost = _provider_manifest_price_cost(
                raw_model.get("input_token_price_per_m"),
                price_scale=price_scale,
            )
            completion_cost = _provider_manifest_price_cost(
                raw_model.get("output_token_price_per_m"),
                price_scale=price_scale,
            )
            if token_video and (prompt_cost != 0 or completion_cost <= 0 or "price_tiers" in raw_model):
                continue
            resolution_prices = None
            if "output_token_price_per_m_by_resolution" in raw_model:
                raw_resolution_prices = raw_model["output_token_price_per_m_by_resolution"]
                if not token_video or not isinstance(raw_resolution_prices, dict):
                    continue
                resolution_prices = {}
                for resolution, raw_price in raw_resolution_prices.items():
                    price = _provider_manifest_exact_integer(raw_price)
                    if (
                        (resolution not in {"480p", "720p", "1080p"} and hub_media is None)
                        or price is None or price <= 0
                        or (resolution in {"480p", "720p"} and price * price_scale != completion_cost)
                    ):
                        break
                    resolution_prices[resolution] = _provider_manifest_customer_price(
                        price * price_scale,
                        apply_markup=not provider_model_uses_passthrough_retail_price(provider_slug, model_id),
                    )
                if len(resolution_prices) != len(raw_resolution_prices):
                    continue
            if (embedding or decision) and (
                prompt_cost <= 0 or completion_cost != 0
                or "price_tiers" in raw_model or (not rune and "cached_input_token_price_per_m" in raw_model)
            ):
                continue
            cached_raw = raw_model.get("cached_input_token_price_per_m")
            cached_cost = _provider_manifest_optional_price_cost(
                cached_raw,
                price_scale=price_scale,
            )
            raw_request_price = raw_model.get("fixed_request_price_microdollars", 0)
            if (
                isinstance(raw_request_price, bool)
                or not isinstance(raw_request_price, int)
                or raw_request_price < 0
            ):
                continue
            request_price = customer_fixed_price_microdollars(raw_request_price)
            if fixed_price_image:
                # The enclave sends an exact fixed-price hold; applying the
                # global token-price floor here would add a second,
                # prompt-length-dependent charge.
                prompt_price = 0
                completion_price = 0
                cached_price = None
                tiers = _flat_tier(0, 0)
            else:
                apply_markup = not provider_model_uses_passthrough_retail_price(
                    provider_slug,
                    model_id,
                )
                prompt_price = _provider_manifest_customer_price(
                    prompt_cost,
                    apply_markup=apply_markup,
                )
                completion_price = _provider_manifest_customer_price(
                    completion_cost,
                    apply_markup=apply_markup,
                )
                cached_price = (
                    _provider_manifest_cached_customer_price(
                        cached_cost,
                        provider_slug=provider_slug,
                        apply_markup=apply_markup,
                    )
                    if cached_cost is not None
                    else None
                )
                try:
                    tiers = _provider_manifest_price_tiers(
                        raw_model,
                        prompt_price,
                        completion_price,
                        cached_price,
                        price_scale=price_scale,
                        apply_markup=apply_markup,
                        provider_slug=provider_slug,
                    )
                except ValueError:
                    # A malformed pricing tier is an accounting ambiguity. Do
                    # not create a route at the cheaper headline price.
                    continue
            if embedding or decision or (provider_slug, model_id) in INPUT_ONLY_PROVIDER_MODELS:
                if not (embedding or decision) and not provider_manifest_price_profile_is_valid(raw_model):
                    continue
                completion_price = 0
                tiers = _flat_tier(prompt_price, 0, cached_price if rune else None)
            if token_video or hub_media is not None:
                prompt_price, cached_price = 0, None
                tiers = _flat_tier(0, completion_price)
            publisher = (
                _author_provider(model_id, [{"tr_provider_slug": provider_slug}]) or provider_slug
            )
            context_length = _as_positive_int(raw_model.get("context_length"))
            # Provider manifests name the output cap either way. A row its
            # adapter marks limits_source = "placeholder" (a guessed default,
            # or a saved value the adapter could not confirm) states no cap,
            # and neither does one larger than the row's own window.
            output_cap = None if raw_model.get("limits_source") == "placeholder" else (
                _as_positive_int(raw_model.get("max_output_tokens"))
                or _as_positive_int(raw_model.get("max_completion_tokens"))
                or None
            )
            if output_cap is not None and context_length and output_cap > context_length:
                output_cap = None
            name = str(raw_model.get("display_name") or raw_model.get("title") or model_id)
            supported_parameters = manifest_supported_parameters(
                raw_model,
                supports_chat="chat/completions" in endpoint_types,
                supports_embeddings=embedding,
            )
            if model_id == PHALA_QWEN_EMBED:
                # Fixed 4096-dimensional float vectors. Never advertise truncation.
                supported_parameters = ()
            reliability = raw_model.get("reliability")
            if not isinstance(reliability, dict):
                reliability = {}

            model = Model(
                id=model_id,
                name=name,
                provider=publisher,
                context_length=context_length,
                upstream_id=upstream_id,
                supports_chat="chat/completions" in endpoint_types,
                supports_embeddings=embedding,
                supports_messages=publisher == "anthropic",
                supports_decide=decision,
                supports_video=token_video,
                supported_parameters=supported_parameters,
                input_modalities=_modalities(
                    raw_model.get("input_modalities"),
                    default=("text",),
                ),
                output_modalities=("video",) if token_video else ("decision",) if decision else ("embeddings",) if embedding else _modalities(
                    raw_model.get("output_modalities"),
                    default=("text",),
                ),
                # Availability comes from the explicit provider-native
                # endpoints below. Do not let _build_endpoints synthesize
                # publisher-direct routes for supplemental-only models
                # such as deepseek/deepseek-ocr-2@deepseek.
                prepaid_available=False,
                byok_available=False,
                prompt_price_microdollars_per_million_tokens=prompt_price,
                completion_price_microdollars_per_million_tokens=completion_price,
                published_prompt_price_microdollars_per_million_tokens=prompt_price,
                published_completion_price_microdollars_per_million_tokens=completion_price,
                request_price_microdollars=request_price,
                price_tiers=tiers,
                published_price_tiers=tiers,
                documentation=_model_documentation(raw_model.get("documentation")),
            )
            if provider_slug in GATEWAY_PREPAID_PROVIDER_SLUGS:
                credits_id = f"{model_id}@{provider_slug}/prepaid"
                credits = ModelEndpoint(
                    id=credits_id,
                    model_id=model_id,
                    provider=provider_slug,
                    usage_type="Credits",
                    upstream_id=upstream_id,
                    supported_parameters=supported_parameters,
                    input_modalities=model.input_modalities,
                    context_length=context_length,
                    max_completion_tokens=output_cap,
                    prompt_price_microdollars_per_million_tokens=prompt_price,
                    completion_price_microdollars_per_million_tokens=completion_price,
                    published_prompt_price_microdollars_per_million_tokens=prompt_price,
                    published_completion_price_microdollars_per_million_tokens=completion_price,
                    request_price_microdollars=request_price,
                    price_tiers=tiers,
                    published_price_tiers=tiers,
                    first_token_timeout_seconds=_positive_float(
                        reliability.get("first_token_timeout_seconds")
                    ),
                    completion_timeout_seconds=_positive_float(
                        reliability.get("completion_timeout_seconds")
                    ),
                    stream_idle_timeout_seconds=_positive_float(
                        reliability.get("stream_idle_timeout_seconds")
                    ),
                    catalog_valid_until=_EXPIRED_PROVIDER_MANIFEST if archive else catalog_valid_until,
                    output_token_price_per_m_by_resolution=resolution_prices,
                )
                if archived_routes is not None:
                    archived_routes[credits_id] = (model, credits)
                    continue
                endpoints[credits_id] = credits

            existing = models.get(model_id)
            if existing is None:
                models[model_id] = model
            else:
                models[model_id] = replace(
                    existing,
                    # The row that created the model may state no window while
                    # a later route's does; 0 would publish an unusable window.
                    context_length=existing.context_length or model.context_length,
                    input_modalities=tuple(
                        dict.fromkeys((*existing.input_modalities, *model.input_modalities))
                    ),
                    output_modalities=_merged_output_modalities(existing, model),
                    documentation=existing.documentation or model.documentation,
                )
            if (provider.supports_byok and model_id not in {"google/gemini-decision-1", *GOOGLE_SQUARE_IMAGES}
                    and model_id != PHALA_QWEN_EMBED
                    and not (provider_slug == "fireworks" and model_id in FIREWORKS_NATIVE_PROTOCOLS)
                    and model_id not in OPENAI_IMAGE_26 and not system_one):
                byok_id = f"{model_id}@{provider_slug}/byok"
                endpoints[byok_id] = ModelEndpoint(
                    id=byok_id,
                    model_id=model_id,
                    provider=provider_slug,
                    usage_type="BYOK",
                    upstream_id=upstream_id,
                    supported_parameters=supported_parameters,
                    input_modalities=model.input_modalities,
                    context_length=context_length,
                    max_completion_tokens=output_cap,
                    prompt_price_microdollars_per_million_tokens=prompt_price,
                    completion_price_microdollars_per_million_tokens=completion_price,
                    published_prompt_price_microdollars_per_million_tokens=prompt_price,
                    published_completion_price_microdollars_per_million_tokens=completion_price,
                    request_price_microdollars=request_price,
                    price_tiers=tiers,
                    published_price_tiers=tiers,
                    first_token_timeout_seconds=_positive_float(
                        reliability.get("first_token_timeout_seconds")
                    ),
                    completion_timeout_seconds=_positive_float(
                        reliability.get("completion_timeout_seconds")
                    ),
                    stream_idle_timeout_seconds=_positive_float(
                        reliability.get("stream_idle_timeout_seconds")
                    ),
                    catalog_valid_until=catalog_valid_until,
                    output_token_price_per_m_by_resolution=resolution_prices,
                )
    return models, endpoints


def _decision_models() -> dict[str, Model]:
    """Seed hosted decision models (input-only pricing, no text output)."""
    models: dict[str, Model] = {}
    for spec in _DECISION_SPECS:
        if spec["provider"] not in PROVIDERS:
            continue
        manifest_cost = _input_only_manifest_cost(
            spec["provider"], spec["id"], model_type="decision", endpoint="decide"
        )
        if manifest_cost is None:
            prompt_price, published_price, _cost = _priced(spec["cost_dollars_per_million"])
        else:
            prompt_price = _customer_price(manifest_cost)
            published_price = prompt_price
        models[spec["id"]] = Model(
            id=spec["id"],
            name=spec["name"],
            provider=spec["provider"],
            context_length=spec["context_length"],
            upstream_id=spec["upstream_id"],
            supports_chat=False,
            supports_messages=False,
            supports_decide=True,
            output_modalities=("decision",),
            prepaid_available=True,
            byok_available=False,
            prompt_price_microdollars_per_million_tokens=prompt_price,
            completion_price_microdollars_per_million_tokens=0,
            published_prompt_price_microdollars_per_million_tokens=published_price,
            published_completion_price_microdollars_per_million_tokens=0,
            price_tiers=_flat_tier(prompt_price, 0, None),
            published_price_tiers=_flat_tier(published_price, 0, None),
        )
    return models


def _decision_fallback_endpoints(models: dict[str, Model]) -> dict[str, ModelEndpoint]:
    """Extra prepaid hosts for a hosted decision model.

    `_build_endpoints` synthesizes one endpoint per model, on the model's own
    provider (the vendor). A fallback host serves the same model under a
    different upstream id and may charge a different rate, so its endpoint is
    built here with ITS price: the host that serves a request is the host that
    bills it. The manifest price wins over the checked-in fallback, exactly as
    it does for the primary route.
    """
    endpoints: dict[str, ModelEndpoint] = {}
    for spec in _DECISION_SPECS:
        model = models.get(spec["id"])
        if model is None:
            continue
        for route in spec["fallback_routes"]:
            provider = route["provider"]
            if provider not in PROVIDERS or provider not in GATEWAY_PREPAID_PROVIDER_SLUGS:
                continue
            manifest_cost = _input_only_manifest_cost(
                provider, spec["id"], model_type="decision", endpoint="decide"
            )
            if manifest_cost is None:
                prompt_price, published_price, _cost = _priced(route["cost_dollars_per_million"])
            else:
                prompt_price = _customer_price(manifest_cost)
                published_price = prompt_price
            endpoint = replace(
                _endpoint(
                    model,
                    usage_type="Credits",
                    provider=provider,
                    upstream_id=route["upstream_id"],
                ),
                prompt_price_microdollars_per_million_tokens=prompt_price,
                completion_price_microdollars_per_million_tokens=0,
                published_prompt_price_microdollars_per_million_tokens=published_price,
                published_completion_price_microdollars_per_million_tokens=0,
            )
            endpoints[endpoint.id] = endpoint
    return endpoints


def _embedding_models() -> dict[str, Model]:
    """Seed the embedding-model catalog (input-only pricing).

    Provider manifests override the checked-in fallback price when an hourly
    first-party parser has produced a current embedding row. Static specs
    remain the last-known-good fallback for providers that do not publish a
    parseable price source.
    """
    models: dict[str, Model] = {}
    for spec in _EMBEDDING_SPECS:
        if spec["provider"] not in PROVIDERS:
            continue
        manifest_cost = _embedding_manifest_cost(spec)
        if manifest_cost is None:
            prompt_price, published_price, _cost = _priced(spec["cost_dollars_per_million"])
        else:
            prompt_price = _customer_price(manifest_cost)
            published_price = prompt_price
        models[spec["id"]] = Model(
            id=spec["id"],
            name=spec["name"],
            provider=spec["provider"],
            context_length=spec["context_length"],
            upstream_id=spec["upstream_id"],
            supports_chat=False,
            supports_messages=False,
            supports_embeddings=True,
            supported_parameters=manifest_supported_parameters(
                {}, supports_chat=False, supports_embeddings=True
            ),
            output_modalities=("embeddings",),
            prepaid_available=True,
            byok_available=True,
            prompt_price_microdollars_per_million_tokens=prompt_price,
            completion_price_microdollars_per_million_tokens=0,
            published_prompt_price_microdollars_per_million_tokens=published_price,
            published_completion_price_microdollars_per_million_tokens=0,
            price_tiers=_flat_tier(prompt_price, 0, None),
            published_price_tiers=_flat_tier(published_price, 0, None),
        )
    for path in sorted(_PROVIDER_MODELS_DIR.glob("*.json")):
        provider_slug = path.stem
        provider = PROVIDERS.get(provider_slug)
        if provider is None or not provider.supports_embeddings:
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = raw.get("models") if isinstance(raw, dict) else None
        if not isinstance(rows, list):
            continue
        price_scale = _provider_manifest_price_scale(raw)
        for row in rows:
            if (
                not isinstance(row, dict)
                or row.get("routable") is False
                or row.get("model_type") != "embedding"
            ):
                continue
            endpoints = {str(item) for item in (row.get("endpoints") or [])}
            if "embeddings" not in endpoints:
                continue
            model_id = row.get("id")
            upstream_id = row.get("upstream_id")
            if not isinstance(model_id, str) or not model_id:
                continue
            if not isinstance(upstream_id, str) or not upstream_id:
                continue
            # Its exact prepaid embedding endpoint is built by supplemental
            # ingestion. Do not replace the shared model or synthesize BYOK.
            if provider_slug in {"fireworks", "hetzner", "phala"} or model_id == PHALA_QWEN_EMBED:
                continue
            input_cost = _provider_manifest_price_cost(
                row.get("input_token_price_per_m"),
                price_scale=price_scale,
            )
            if input_cost <= 0:
                continue
            prompt_price = _customer_price(input_cost)
            context_length = _as_positive_int(row.get("context_length")) or 8192
            input_modalities = tuple(
                str(value) for value in (row.get("input_modalities") or ["text"])
            )
            models[model_id] = Model(
                id=model_id,
                name=str(row.get("display_name") or model_id),
                provider=provider_slug,
                context_length=context_length,
                upstream_id=upstream_id,
                supports_chat=False,
                supports_messages=False,
                supports_embeddings=True,
                supported_parameters=manifest_supported_parameters(
                    {}, supports_chat=False, supports_embeddings=True
                ),
                input_modalities=input_modalities,
                output_modalities=("embeddings",),
                prepaid_available=provider.supports_prepaid,
                byok_available=provider.supports_byok,
                prompt_price_microdollars_per_million_tokens=prompt_price,
                completion_price_microdollars_per_million_tokens=0,
                published_prompt_price_microdollars_per_million_tokens=prompt_price,
                published_completion_price_microdollars_per_million_tokens=0,
                price_tiers=_flat_tier(prompt_price, 0, None),
                published_price_tiers=_flat_tier(prompt_price, 0, None),
            )
    return models


def _rerank_models(*, ended_by: datetime | None = None) -> dict[str, Model]:
    """Load priced rerank metadata for providers with rerank enabled. With
    ended_by, only the routes that had retired by then, as they were sold."""
    models: dict[str, Model] = {}
    for path in sorted(_PROVIDER_MODELS_DIR.glob("*.json")):
        provider_slug = path.stem
        provider = PROVIDERS.get(provider_slug)
        if provider is None or not provider.supports_rerank:
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = raw.get("models") if isinstance(raw, dict) else None
        if not isinstance(rows, list):
            continue
        price_scale = _provider_manifest_price_scale(raw)
        for row in rows:
            if ended_by is not None and isinstance(row, dict):
                row = _as_before_retirement(provider_slug, row, ended_by=ended_by)
            if (
                not isinstance(row, dict)
                or row.get("routable") is False
                or row.get("model_type") != "rerank"
                or not provider_manifest_row_price_is_valid(row)
            ):
                continue
            endpoints = {str(item) for item in (row.get("endpoints") or [])}
            if endpoints != {"rerank"}:
                continue
            model_id = row.get("id")
            upstream_id = row.get("upstream_id")
            if not isinstance(model_id, str) or not model_id:
                continue
            if not isinstance(upstream_id, str) or not upstream_id:
                continue
            if provider_slug == "fireworks" and FIREWORKS_NATIVE_PROTOCOLS.get(model_id) != (upstream_id, "rerank"):
                continue
            input_cost = _provider_manifest_price_cost(
                row.get("input_token_price_per_m"),
                price_scale=price_scale,
            )
            if input_cost <= 0:
                continue
            prompt_price = _customer_price(input_cost)
            context_length = _as_positive_int(row.get("context_length")) or 8192
            input_modalities = tuple(
                str(value) for value in (row.get("input_modalities") or ["text"])
            )
            models[model_id] = Model(
                id=model_id,
                name=str(row.get("display_name") or model_id),
                provider=provider_slug,
                context_length=context_length,
                upstream_id=upstream_id,
                supports_chat=False,
                supports_messages=False,
                supports_embeddings=False,
                supports_rerank=True,
                supported_parameters=(),
                input_modalities=input_modalities,
                output_modalities=("scores",),
                prepaid_available=provider.supports_prepaid,
                byok_available=False,
                prompt_price_microdollars_per_million_tokens=prompt_price,
                completion_price_microdollars_per_million_tokens=0,
                published_prompt_price_microdollars_per_million_tokens=prompt_price,
                published_completion_price_microdollars_per_million_tokens=0,
                price_tiers=_flat_tier(prompt_price, 0, None),
                published_price_tiers=_flat_tier(prompt_price, 0, None),
            )
    return models


def _embedding_manifest_cost(spec: _EmbeddingSpec) -> int | None:
    """Return a provider-manifest input cost in microdollars/M, if valid."""
    return _input_only_manifest_cost(
        spec["provider"], spec["id"], model_type="embedding", endpoint="embeddings"
    )


def _input_only_manifest_cost(
    provider: str, model_id: str, *, model_type: str, endpoint: str
) -> int | None:
    """Manifest input cost for an input-only row (embedding or decision)."""
    path = _PROVIDER_MODELS_DIR / f"{provider}.json"
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rows = raw.get("models")
    if not isinstance(rows, list):
        return None
    price_scale = _provider_manifest_price_scale(raw)
    for row in rows:
        if not isinstance(row, dict) or row.get("id") != model_id:
            continue
        if row.get("model_type") != model_type:
            return None
        if endpoint not in {str(item) for item in (row.get("endpoints") or [])}:
            return None
        cost = _provider_manifest_price_cost(
            row.get("input_token_price_per_m"),
            price_scale=price_scale,
        )
        return cost if cost > 0 else None
    return None


def _provider_manifest_dark_model_ids() -> dict[str, frozenset[str]]:
    """Return provider-native routes explicitly held by fresh discovery."""

    dark: dict[str, frozenset[str]] = {}
    for path in _PROVIDER_MODELS_DIR.glob("*.json"):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        provider_slug = raw.get("provider")
        rows = raw.get("models")
        if not isinstance(provider_slug, str) or not isinstance(rows, list):
            continue
        if path.stem == "scaledown_toolcall":
            if provider_slug != "scaledown":
                continue
            rows = [row for row in rows if isinstance(row, dict) and row.get("id") == _TOOLCALL]
        elif provider_slug == "scaledown":
            rows = [row for row in rows if isinstance(row, dict) and row.get("id") != _TOOLCALL]
        dark[provider_slug] = dark.get(provider_slug, frozenset()) | frozenset(
            row["id"]
            for row in rows
            if isinstance(row, dict)
            and isinstance(row.get("id"), str)
            and row.get("routable") is False
        )
    return dark


def _filter_unserved_provider_endpoints(
    endpoints: dict[str, ModelEndpoint],
    *,
    explicit_model_ids: frozenset[str] = frozenset(),
    at: datetime | None = None,
) -> dict[str, ModelEndpoint]:
    """Drop a provider's prepaid (Credits) endpoints for models it doesn't
    serve on our account. Only Credits routes use OUR provider key, so only
    those 502 on an account mismatch — BYOK routes use the customer's own key
    (their account may serve a different model set), so they're left intact.

    Seven complementary filters apply:
      * operator hold    — drop deliberately disabled provider/model routes for
        every usage type, including third-party Lightning/Cloudflare passthrough.
      * closed weights   — drop every route (Credits and BYOK) for a closed-weight
        model on a provider that is not its maker or an authorized cloud
        (see trusted_router.closed_weight_routes).
      * provider deprecation — drop a disabled upstream route on one provider for
        every usage type (Nebius June 2026 retirements).
      * discovery hold   — drop prepaid routes explicitly held by a fresh
        provider-native manifest (failed canary, missing price, or delisting).
      * allowlist        — keep only manifest-listed routes for authoritative
        providers and account-verified Credits models for static allowlists.
      * model denylist    — drop the listed Credits models on EVERY provider (GPT-5.4/pro).
      * provider denylist — drop a Credits model on ONE provider only (gmi closed models).
    """
    allow = dict(_PROVIDER_SERVED_MODEL_ALLOWLIST)
    dark = _provider_manifest_dark_model_ids()
    for provider_slug in _AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS:
        allow[provider_slug] = _authoritative_provider_model_ids(provider_slug, at=at)

    def _keep(endpoint: ModelEndpoint) -> bool:
        if provider_model_operator_held(endpoint.provider, endpoint.model_id, endpoint.upstream_id):
            return False
        if closed_weight_route_disallowed(endpoint.provider, endpoint.model_id):
            return False
        if endpoint.usage_type == "Credits" and endpoint.provider in PREPAID_PROVIDER_HOLD_REASONS:
            return False
        # A route its own provider's manifest marks dark (delisted, held, or
        # without a price) is not served, explicit media routes included.
        if endpoint.usage_type == "Credits" and endpoint.model_id in dark.get(
            endpoint.provider, frozenset()
        ):
            return False
        # A scheduled retirement ends every route, explicit media routes
        # included: speech/transcription endpoints skip the chat allowlist
        # below, not the provider's announced cutover.
        if provider_model_retired(endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at):
            return False
        # Async media routes are registered only after their provider-native
        # queue contracts are implemented and tested. Chat /models manifests
        # do not list video models, so applying the chat allowlist here would
        # incorrectly remove those explicit routes.
        if endpoint.model_id in explicit_model_ids:
            return True
        if _is_provider_deprecated_model(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at,
        ):
            return False
        if (
            endpoint.provider in _AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS
            and endpoint.model_id not in allow[endpoint.provider]
        ):
            return False
        if endpoint.usage_type != "Credits":
            return True
        if endpoint.provider in allow and endpoint.model_id not in allow[endpoint.provider]:
            return False
        if endpoint.model_id in _UNSERVED_CREDITS_MODELS:
            return False
        if endpoint.model_id in _PROVIDER_UNSERVED_CREDITS_MODELS.get(
            endpoint.provider, frozenset()
        ):
            return False
        return True

    return {endpoint_id: endpoint for endpoint_id, endpoint in endpoints.items() if _keep(endpoint)}
