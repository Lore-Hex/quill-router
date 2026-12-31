"""Model registry — builds the MODELS and MODEL_ENDPOINTS dicts at import time.

This is the money-critical construction of TR's catalog: the hand-coded Auto
seed plus every model/endpoint ingested from data/openrouter_snapshot.json and
the supplemental provider manifests, priced uniformly (cost x1.055, $0.01/M
floor). Split out of catalog.py so the ~575-line import-time build lives on its
own; catalog.py re-exports MODELS/MODEL_ENDPOINTS and layers the privacy /
routing / serialization query helpers on top. No catalog.py functions are used
here (verified) so there is no import cycle: this module depends only on the
catalog_data / catalog_ingest / pricing leaves."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from trusted_router import design_billing, fortanix_launch, provider_lifecycle
from trusted_router.catalog_aliases import MODEL_LISTING_ALIASES, consolidate_model_routes
from trusted_router.catalog_data import (  # noqa: F401 - re-exported for back-compat
    _EMBEDDING_SPECS,
    _MODEL_PROVIDER_PRIVACY_OVERRIDES,
    _PROVIDER_DISPLAY_ORDER,
    _PROVIDER_SERVED_MODEL_ALLOWLIST,
    _PROVIDER_UNSERVED_CREDITS_MODELS,
    _UNSERVED_CREDITS_MODELS,
    ADVISOR_CATALOG_MODEL_ORDERS,
    ADVISOR_MODEL_ID,
    ARCHIMEDES_1_0_BACKING_MODEL_ID,
    ARCHIMEDES_1_0_MODEL_ID,
    ARISTOTLE_1_0_MODEL_ID,
    ARISTOTLE_1_1_MODEL_ID,
    ARISTOTLE_2_0_MODEL_ID,
    ARISTOTLE_MODEL_ID,
    ATHENA_1_0_MODEL_ID,
    ATHENA_2_0_MODEL_ID,
    ATHENA_MODEL_ID,
    AUTO_MODEL_ID,
    CANONICAL_ORCHESTRATION_MODEL_ID,
    CHEAP_MODEL_ID,
    CONFIDENTIAL_MODEL_ID,
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
    DEFAULT_AUTO_MODEL_ORDER,
    E2E_MODEL_ID,
    EU_FOCUSED_PROVIDER_ORDER,
    EU_MODEL_ID,
    FAST_MODEL_ID,
    FREE_MODEL_ID,
    FRONTIER_MODEL_ID,
    FUSION_CODE_MODEL_ID,
    FUSION_MODEL_ID,
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    GRADE_MEMBERS,
    IRIS_1_0_MODEL_ID,
    IRIS_2_0_MODEL_ID,
    IRIS_3_0_MODEL_ID,
    IRIS_CODE_1_0_MODEL_ID,
    IRIS_CODE_MODEL_ID,
    IRIS_MODEL_ID,
    LIBERTY_1_0_1M_MODEL_ID,
    LIBERTY_1_0_MODEL_ID,
    LIBERTY_2_0_MODEL_ID,
    LIBERTY_3_0_MODEL_ID,
    LIBERTY_4_0_MODEL_ID,
    LIBERTY_4_1_MODEL_ID,
    MAPREDUCE_CATALOG_MODEL_ORDER,
    MAPREDUCE_MODEL_ID,
    META_MODEL_IDS,
    MISTRAL_LARGE_MODEL_ID,
    MONITOR_MODEL_ID,
    NAMED_DECISION_MODEL_PROVIDERS,
    NAMED_DECISION_MODELS,
    OPEN_PATCHER_A1_MODEL_ID,
    OPEN_PATCHER_FAST1_MODEL_ID,
    OPEN_PATCHER_G1_MODEL_ID,
    OPEN_PATCHER_G2_MODEL_ID,
    OPEN_PATCHER_G3_MODEL_ID,
    OPEN_PATCHER_S1_MODEL_ID,
    OPEN_PATCHER_S2_MODEL_ID,
    OPEN_PATCHER_S3_MODEL_ID,
    ORCHESTRATION_LEGACY_ALIAS_MODEL_IDS,
    ORCHESTRATION_PRIMITIVE_BY_MODEL_ID,
    ORCHESTRATION_PRIMITIVE_MODEL_IDS,
    ORCHESTRATION_PRIMITIVE_NAMES,
    ORCHESTRATION_ROLLING_ALIAS_MODEL_IDS,
    PARASAIL_LIBERTY_2_0_MODEL_ID,
    PLATO_1_0_MODEL_ID,
    PLATO_3_0_MODEL_ID,
    PLATO_4_0_MODEL_ID,
    PLATO_MODEL_ID,
    PLATO_PRO_1_0_MODEL_ID,
    PLATO_PRO_2_0_MODEL_ID,
    PLATO_PRO_MODEL_ID,
    PRIVACY_TIER_ALIASES,
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_LABELS,
    PRIVACY_TIER_NO_STORE,
    PRIVACY_TIER_STANDARD,
    PRIVACY_TIER_ZERO_RETENTION,
    PRIVATE_PROXY_MODEL_TARGETS,
    PROMETHEUS_1_0_1M_MODEL_ID,
    PROMETHEUS_1_0_MODEL_ID,
    PROMETHEUS_2_0_MODEL_ID,
    PROMETHEUS_3_0_MODEL_ID,
    PROMETHEUS_4_0_MODEL_ID,
    PROMETHEUS_CODE_1_0_MODEL_ID,
    PROMETHEUS_CODE_MODEL_ID,
    PROMETHEUS_MODEL_ID,
    PROVIDER_JURISDICTION_US,
    PROVIDERS,
    SELECTOR_CATALOG_MODEL_ORDER,
    SELECTOR_MODEL_ID,
    SOCRATES_1_0_MODEL_ID,
    SOCRATES_1_1_MODEL_ID,
    SOCRATES_2_0_MODEL_ID,
    SOCRATES_3_0_MODEL_ID,
    SOCRATES_ADVISOR_MODEL_ORDER,
    SOCRATES_CATALOG_MODEL_ORDER,
    SOCRATES_MODEL_ID,
    SOCRATES_PRO_1_0_MODEL_ID,
    SOCRATES_PRO_MODEL_ID,
    SOCRATES_PRO_PLUS_1_0_MODEL_ID,
    SOCRATES_PRO_PLUS_MODEL_ID,
    SOCRATES_WORKER_MODEL_ORDER,
    SUBAGENT_MODEL_ID,
    SYNTH_BUDGET_MODEL_ORDER,
    SYNTH_CODE_BUDGET_1_MODEL_ORDER,
    SYNTH_CODE_BUDGET_MODEL_ORDER,
    SYNTH_CODE_FRONTIER_MODEL_ORDER,
    SYNTH_CODE_MODEL_ID,
    SYNTH_CODE_QUALITY_1_MODEL_ORDER,
    SYNTH_CODE_QUALITY_MODEL_ORDER,
    SYNTH_FRONTIER_1_MODEL_ORDER,
    SYNTH_FRONTIER_MINI_MODEL_ORDER,
    SYNTH_FRONTIER_MODEL_ORDER,
    SYNTH_IRIS_1_MODEL_ORDER,
    SYNTH_IRIS_2_MODEL_ORDER,
    SYNTH_IRIS_3_MODEL_ORDER,
    SYNTH_MODEL_ID,
    SYNTH_PROMETHEUS_1_MODEL_ORDER,
    SYNTH_PROMETHEUS_2_MODEL_ORDER,
    SYNTH_PROMETHEUS_3_MODEL_ORDER,
    SYNTH_QUALITY_1M_MODEL_ORDER,
    SYNTH_QUALITY_MODEL_ORDER,
    TIER_MODEL_ORDERS,
    TRUSTED_MODEL_ID,
    US_PROVIDER_ONLY_MODEL_IDS,
    VERIFIED_MODEL_ID,
    ZDR_MODEL_ID,
    ZEUS_1_0_MINI_MODEL_ID,
    ZEUS_1_0_MODEL_ID,
    ZEUS_2_0_MODEL_ID,
    ZEUS_3_0_MODEL_ID,
    ZEUS_CODE_1_0_MODEL_ID,
    ZEUS_CODE_MODEL_ID,
    ZEUS_MODEL_ID,
    Model,
    ModelDocumentation,
    ModelEndpoint,
    ModelProviderPrivacyOverride,
    NamedDecisionModel,
    Provider,
    _EmbeddingSpec,
)
from trusted_router.catalog_deployment import apply_gateway_admission_holds
from trusted_router.catalog_ingest import (  # noqa: F401 - used by import-time build below
    _AUTHOR_TO_PROVIDER_SLUG,
    _EXPIRED_PROVIDER_MANIFEST,
    _INGEST_PATH,
    _PROVIDER_DEPRECATED_UPSTREAM_MODELS,
    _PROVIDER_MODELS_DIR,
    _REFUSED_UNPRICED_ROWS,
    _apply_provider_manifest_expiry,
    _author_provider,
    _build_endpoints,
    _context_window,
    _decision_fallback_endpoints,
    _decision_models,
    _embedding_models,
    _endpoint,
    _filter_unserved_provider_endpoints,
    _ingested_models_and_endpoints,
    _is_provider_deprecated_model,
    _merged_output_modalities,
    _rerank_models,
    _supplemental_provider_models_and_endpoints,
)
from trusted_router.catalog_privacy import endpoint_meets_privacy_requirement
from trusted_router.closed_weight_routes import closed_weight_route_disallowed
from trusted_router.gateway_confidential_routes import gateway_supports_floor
from trusted_router.partner_billing import (
    PARASAIL_LIBERTY_2_0_INPUT_MICRODOLLARS_PER_MILLION,
    PARASAIL_LIBERTY_2_0_MINIMUM_CHARGE_MICRODOLLARS,
    PARASAIL_LIBERTY_2_0_OUTPUT_MICRODOLLARS_PER_MILLION,
)
from trusted_router.polyphemus import MODEL_ID as POLYPHEMUS_MODEL_ID
from trusted_router.polyphemus import SELECTOR_PROMPT_MICRODOLLARS_PER_MILLION
from trusted_router.pricing import (  # noqa: F401 - re-exported for back-compat
    _CACHE_READ_PRICE_MULTIPLIER,
    _CACHE_WRITE_PRICE_MULTIPLIER,
    _DEFAULT_CACHE_READ_MULTIPLIER,
    _DEFAULT_CACHE_WRITE_MULTIPLIER,
    _PRICE_FLOOR_MICRODOLLARS_PER_M,
    _PRICE_MARKUP_RATIO,
    ModelPricingKwargs,
    PriceTier,
    _as_positive_int,
    _customer_price,
    _customer_price_from_dollars_per_token,
    _flat_tier,
    _priced,
    _provider_manifest_price_cost,
    _provider_manifest_price_scale,
    _provider_manifest_price_tiers,
    _read_pricing_tiers,
    cache_token_prices_microdollars,
    customer_fixed_price_microdollars,
    select_price_tier,
)
from trusted_router.provider_contracts import (
    GCP_NATIVE_SPEECH,
    LOCAL_GATEWAY_MODELS,
    PEANUT_ID,
    PREPAID_PROVIDER_HOLD_REASONS,
    STEALTH_RED_DOLPHIN,
    WALNUT_ID,
)
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.request_capabilities import normalize_request_capabilities
from trusted_router.speech import SPEECH_MODELS
from trusted_router.transcription import TRANSCRIPTION_MODELS
from trusted_router.venice_videos import VIDEO_UPSTREAM_IDS as _VENICE_VIDEO_UPSTREAM_IDS
from trusted_router.venice_videos import unlisted_videos
from trusted_router.web_fetch import FETCH_MODEL_ID, FETCH_PRICE_MICRODOLLARS, FETCH_PRICING_SOURCE

# Catalog seed — only TR's Auto meta-model is hand-coded. Every other
# entry comes from `_INGESTED_MODELS` below, which is built from
# `data/openrouter_snapshot.json`. That guarantees pricing is uniformly
# `cost × 1.055, $0.01/M floor` (per the formula), and that the catalog
# lists every model from every provider TR has a key for — no
# hand-curated subset to drift out of sync with reality.
MODELS: dict[str, Model] = {
    AUTO_MODEL_ID: Model(
        id=AUTO_MODEL_ID,
        name="TrustedRouter Auto",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
        prompt_price_microdollars_per_million_tokens=0,
        completion_price_microdollars_per_million_tokens=0,
        published_prompt_price_microdollars_per_million_tokens=0,
        published_completion_price_microdollars_per_million_tokens=0,
    ),
    FREE_MODEL_ID: Model(
        id=FREE_MODEL_ID,
        name="TrustedRouter Free",
        provider="trustedrouter",
        context_length=128_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    CHEAP_MODEL_ID: Model(
        id=CHEAP_MODEL_ID,
        name="TrustedRouter Cheap",
        provider="trustedrouter",
        context_length=128_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    FAST_MODEL_ID: Model(
        id=FAST_MODEL_ID,
        name="TrustedRouter Fast",
        provider="trustedrouter",
        context_length=128_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    "trustedrouter/green": Model(
        id="trustedrouter/green",
        name="TrustedRouter Green",
        provider="trustedrouter",
        context_length=30_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    EU_MODEL_ID: Model(
        id=EU_MODEL_ID,
        name="TrustedRouter EU",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    ZDR_MODEL_ID: Model(
        id=ZDR_MODEL_ID,
        name="TrustedRouter ZDR",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    E2E_MODEL_ID: Model(
        id=E2E_MODEL_ID,
        name="TrustedRouter Verified (E2EE)",
        provider="trustedrouter",
        context_length=128_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    TRUSTED_MODEL_ID: Model(
        id=TRUSTED_MODEL_ID,
        name="TrustedRouter Trusted",
        provider="trustedrouter",
        context_length=128_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    CONFIDENTIAL_MODEL_ID: Model(
        id=CONFIDENTIAL_MODEL_ID,
        name="TrustedRouter Verified (Confidential alias)",
        provider="trustedrouter",
        context_length=128_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    VERIFIED_MODEL_ID: Model(
        id=VERIFIED_MODEL_ID,
        name="TrustedRouter Verified",
        provider="trustedrouter",
        context_length=128_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    MONITOR_MODEL_ID: Model(
        id=MONITOR_MODEL_ID,
        name="TrustedRouter Monitor",
        provider="trustedrouter",
        context_length=128_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    SOCRATES_1_0_MODEL_ID: Model(
        id=SOCRATES_1_0_MODEL_ID,
        name="TrustedRouter Socrates 1.0",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    SOCRATES_1_1_MODEL_ID: Model(
        id=SOCRATES_1_1_MODEL_ID,
        name="TrustedRouter Socrates 1.1",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    SOCRATES_2_0_MODEL_ID: Model(
        id=SOCRATES_2_0_MODEL_ID,
        name="TrustedRouter Socrates 2.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    SOCRATES_MODEL_ID: Model(
        id=SOCRATES_MODEL_ID,
        name="TrustedRouter Socrates",
        provider="trustedrouter",
        context_length=1_000_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    ADVISOR_MODEL_ID: Model(
        id=ADVISOR_MODEL_ID,
        name="TrustedRouter Advisor",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    SUBAGENT_MODEL_ID: Model(
        id=SUBAGENT_MODEL_ID,
        name="TrustedRouter Subagent",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    ARISTOTLE_1_0_MODEL_ID: Model(
        id=ARISTOTLE_1_0_MODEL_ID,
        name="TrustedRouter Aristotle 1.0",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    ARISTOTLE_1_1_MODEL_ID: Model(
        id=ARISTOTLE_1_1_MODEL_ID,
        name="TrustedRouter Aristotle 1.1",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    ARISTOTLE_2_0_MODEL_ID: Model(
        id=ARISTOTLE_2_0_MODEL_ID,
        name="TrustedRouter Aristotle 2.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    ARISTOTLE_MODEL_ID: Model(
        id=ARISTOTLE_MODEL_ID,
        name="TrustedRouter Aristotle",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    PLATO_1_0_MODEL_ID: Model(
        id=PLATO_1_0_MODEL_ID,
        name="TrustedRouter Plato 1.0",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    PLATO_3_0_MODEL_ID: Model(
        id=PLATO_3_0_MODEL_ID,
        name="TrustedRouter Plato 3.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    PLATO_MODEL_ID: Model(
        id=PLATO_MODEL_ID,
        name="TrustedRouter Plato",
        provider="trustedrouter",
        context_length=1_000_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    PLATO_PRO_1_0_MODEL_ID: Model(
        id=PLATO_PRO_1_0_MODEL_ID,
        name="TrustedRouter Plato Pro 1.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    PLATO_PRO_2_0_MODEL_ID: Model(
        id=PLATO_PRO_2_0_MODEL_ID,
        name="TrustedRouter Plato Pro 2.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    PLATO_PRO_MODEL_ID: Model(
        id=PLATO_PRO_MODEL_ID,
        name="TrustedRouter Plato Pro",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    SOCRATES_PRO_1_0_MODEL_ID: Model(
        id=SOCRATES_PRO_1_0_MODEL_ID,
        name="TrustedRouter Socrates Pro 1.0",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    SOCRATES_PRO_MODEL_ID: Model(
        id=SOCRATES_PRO_MODEL_ID,
        name="TrustedRouter Socrates Pro",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    SOCRATES_PRO_PLUS_1_0_MODEL_ID: Model(
        id=SOCRATES_PRO_PLUS_1_0_MODEL_ID,
        name="TrustedRouter Socrates Pro Plus 1.0",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    SOCRATES_PRO_PLUS_MODEL_ID: Model(
        id=SOCRATES_PRO_PLUS_MODEL_ID,
        name="TrustedRouter Socrates Pro Plus",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    OPEN_PATCHER_S1_MODEL_ID: Model(
        id=OPEN_PATCHER_S1_MODEL_ID,
        name="TrustedRouter OpenPatcher-S1",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    OPEN_PATCHER_S2_MODEL_ID: Model(
        id=OPEN_PATCHER_S2_MODEL_ID,
        name="TrustedRouter OpenPatcher-S2",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    OPEN_PATCHER_S3_MODEL_ID: Model(
        id=OPEN_PATCHER_S3_MODEL_ID,
        name="TrustedRouter OpenPatcher-S3",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    OPEN_PATCHER_A1_MODEL_ID: Model(
        id=OPEN_PATCHER_A1_MODEL_ID,
        name="TrustedRouter OpenPatcher-A1",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    OPEN_PATCHER_FAST1_MODEL_ID: Model(
        id=OPEN_PATCHER_FAST1_MODEL_ID,
        name="TrustedRouter OpenPatcher-Fast1",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    OPEN_PATCHER_G1_MODEL_ID: Model(
        id=OPEN_PATCHER_G1_MODEL_ID,
        name="TrustedRouter OpenPatcher-G1",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    OPEN_PATCHER_G2_MODEL_ID: Model(
        id=OPEN_PATCHER_G2_MODEL_ID,
        name="TrustedRouter OpenPatcher-G2",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    OPEN_PATCHER_G3_MODEL_ID: Model(
        id=OPEN_PATCHER_G3_MODEL_ID,
        name="TrustedRouter OpenPatcher-G3",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    ATHENA_1_0_MODEL_ID: Model(
        id=ATHENA_1_0_MODEL_ID,
        name="TrustedRouter Athena 1.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
        hidden_public_metadata=True,
    ),
    ATHENA_2_0_MODEL_ID: Model(
        id=ATHENA_2_0_MODEL_ID,
        name="TrustedRouter Athena 2.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
        hidden_public_metadata=True,
    ),
    ATHENA_MODEL_ID: Model(
        id=ATHENA_MODEL_ID,
        name="TrustedRouter Athena",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
        hidden_public_metadata=True,
    ),
    LIBERTY_1_0_MODEL_ID: Model(
        id=LIBERTY_1_0_MODEL_ID,
        name="TrustedRouter Liberty 1.0",
        provider="trustedrouter",
        context_length=262_144,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    LIBERTY_1_0_1M_MODEL_ID: Model(
        id=LIBERTY_1_0_1M_MODEL_ID,
        name="TrustedRouter Liberty 1.0 1M",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    LIBERTY_2_0_MODEL_ID: Model(
        id=LIBERTY_2_0_MODEL_ID,
        name="TrustedRouter Liberty 2.0",
        provider="trustedrouter",
        context_length=262_144,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    PARASAIL_LIBERTY_2_0_MODEL_ID: Model(
        id=PARASAIL_LIBERTY_2_0_MODEL_ID,
        name="Parasail Liberty 2.0",
        provider="parasail",
        context_length=262_144,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
        prompt_price_microdollars_per_million_tokens=(
            PARASAIL_LIBERTY_2_0_INPUT_MICRODOLLARS_PER_MILLION
        ),
        completion_price_microdollars_per_million_tokens=(
            PARASAIL_LIBERTY_2_0_OUTPUT_MICRODOLLARS_PER_MILLION
        ),
        published_prompt_price_microdollars_per_million_tokens=(
            PARASAIL_LIBERTY_2_0_INPUT_MICRODOLLARS_PER_MILLION
        ),
        published_completion_price_microdollars_per_million_tokens=(
            PARASAIL_LIBERTY_2_0_OUTPUT_MICRODOLLARS_PER_MILLION
        ),
        minimum_charge_microdollars=(PARASAIL_LIBERTY_2_0_MINIMUM_CHARGE_MICRODOLLARS),
    ),
    LIBERTY_4_0_MODEL_ID: Model(
        id=LIBERTY_4_0_MODEL_ID,
        name="TrustedRouter Liberty 4.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    LIBERTY_4_1_MODEL_ID: Model(
        id=LIBERTY_4_1_MODEL_ID,
        name="TrustedRouter Liberty 4.1",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    LIBERTY_3_0_MODEL_ID: Model(
        id=LIBERTY_3_0_MODEL_ID,
        name="TrustedRouter Liberty 3.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    SYNTH_MODEL_ID: Model(
        id=SYNTH_MODEL_ID,
        name="TrustedRouter Synth",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    IRIS_MODEL_ID: Model(
        id=IRIS_MODEL_ID,
        name="TrustedRouter Iris",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    PROMETHEUS_MODEL_ID: Model(
        id=PROMETHEUS_MODEL_ID,
        name="TrustedRouter Prometheus",
        provider="trustedrouter",
        context_length=1_000_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    ZEUS_MODEL_ID: Model(
        id=ZEUS_MODEL_ID,
        name="TrustedRouter Zeus",
        provider="trustedrouter",
        context_length=1_000_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    IRIS_1_0_MODEL_ID: Model(
        id=IRIS_1_0_MODEL_ID,
        name="TrustedRouter Iris 1.0",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    IRIS_2_0_MODEL_ID: Model(
        id=IRIS_2_0_MODEL_ID,
        name="TrustedRouter Iris 2.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    IRIS_3_0_MODEL_ID: Model(
        id=IRIS_3_0_MODEL_ID,
        name="TrustedRouter Iris 3.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    PROMETHEUS_1_0_MODEL_ID: Model(
        id=PROMETHEUS_1_0_MODEL_ID,
        name="TrustedRouter Prometheus 1.0",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    PROMETHEUS_1_0_1M_MODEL_ID: Model(
        id=PROMETHEUS_1_0_1M_MODEL_ID,
        name="TrustedRouter Prometheus 1.0 1M",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    PROMETHEUS_2_0_MODEL_ID: Model(
        id=PROMETHEUS_2_0_MODEL_ID,
        name="TrustedRouter Prometheus 2.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    PROMETHEUS_3_0_MODEL_ID: Model(
        id=PROMETHEUS_3_0_MODEL_ID,
        name="TrustedRouter Prometheus 3.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    ZEUS_1_0_MODEL_ID: Model(
        id=ZEUS_1_0_MODEL_ID,
        name="TrustedRouter Zeus 1.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    ZEUS_1_0_MINI_MODEL_ID: Model(
        id=ZEUS_1_0_MINI_MODEL_ID,
        name="TrustedRouter Zeus 1.0 Mini",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    ZEUS_2_0_MODEL_ID: Model(
        id=ZEUS_2_0_MODEL_ID,
        name="TrustedRouter Zeus 2.0",
        provider="trustedrouter",
        context_length=1_048_576,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    PROMETHEUS_4_0_MODEL_ID: Model(
        id=PROMETHEUS_4_0_MODEL_ID,
        name="TrustedRouter Prometheus 4.0",
        provider="trustedrouter",
        context_length=1_000_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    ZEUS_3_0_MODEL_ID: Model(
        id=ZEUS_3_0_MODEL_ID,
        name="TrustedRouter Zeus 3.0",
        provider="trustedrouter",
        context_length=1_000_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    PLATO_4_0_MODEL_ID: Model(
        id=PLATO_4_0_MODEL_ID,
        name="TrustedRouter Plato 4.0",
        provider="trustedrouter",
        context_length=1_000_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    SOCRATES_3_0_MODEL_ID: Model(
        id=SOCRATES_3_0_MODEL_ID,
        name="TrustedRouter Socrates 3.0",
        provider="trustedrouter",
        context_length=1_000_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=False,
    ),
    SYNTH_CODE_MODEL_ID: Model(
        id=SYNTH_CODE_MODEL_ID,
        name="TrustedRouter Synth Code",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    IRIS_CODE_MODEL_ID: Model(
        id=IRIS_CODE_MODEL_ID,
        name="TrustedRouter Iris Code",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    PROMETHEUS_CODE_MODEL_ID: Model(
        id=PROMETHEUS_CODE_MODEL_ID,
        name="TrustedRouter Prometheus Code",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    ZEUS_CODE_MODEL_ID: Model(
        id=ZEUS_CODE_MODEL_ID,
        name="TrustedRouter Zeus Code",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    IRIS_CODE_1_0_MODEL_ID: Model(
        id=IRIS_CODE_1_0_MODEL_ID,
        name="TrustedRouter Iris Code 1.0",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    PROMETHEUS_CODE_1_0_MODEL_ID: Model(
        id=PROMETHEUS_CODE_1_0_MODEL_ID,
        name="TrustedRouter Prometheus Code 1.0",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    ZEUS_CODE_1_0_MODEL_ID: Model(
        id=ZEUS_CODE_1_0_MODEL_ID,
        name="TrustedRouter Zeus Code 1.0",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    FUSION_MODEL_ID: Model(
        id=FUSION_MODEL_ID,
        name="TrustedRouter Synth Legacy Alias",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    FUSION_CODE_MODEL_ID: Model(
        id=FUSION_CODE_MODEL_ID,
        name="TrustedRouter Synth Code Legacy Alias",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    SELECTOR_MODEL_ID: Model(
        id=SELECTOR_MODEL_ID,
        name="TrustedRouter Selector",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
    MAPREDUCE_MODEL_ID: Model(
        id=MAPREDUCE_MODEL_ID,
        name="TrustedRouter MapReduce",
        provider="trustedrouter",
        context_length=200_000,
        supports_messages=False,
        prepaid_available=True,
        byok_available=True,
    ),
}


# Folder where the OpenRouter ingest snapshot lives. Bundled into the
# wheel so production reads from disk; refreshed by
# `scripts/ingest_openrouter_catalog.py` and committed via PR.

# OpenRouter publishes models as `{author}/{slug}` where author maps onto
# one of TR's keyed providers. This drops the `Model.provider` (publisher)
# field for an ingested entry.


# --- Embedding models -----------------------------------------------------
# Hand-curated embedding catalog. Embeddings don't come from the OpenRouter
# chat snapshot or the chat-only provider manifests (`_supplemental_*` skips
# any model_type != chat), so they're seeded here with explicit upstream IDs
# + published per-million INPUT prices. Completion price is always 0 —
# embeddings bill input tokens only. Each model gets a Credits endpoint (if
# its provider is in GATEWAY_PREPAID_PROVIDER_SLUGS) + a BYOK endpoint,
# synthesized by `_build_endpoints` exactly like a chat model, because
# `prepaid_available`/`byok_available` are set.
#
# PRICES are the providers' published per-million input rates as of
# 2026-06-07 (markup + $0.01/M floor applied via `_priced`); the
# pricing-refresh job should true them up. supports_chat=False keeps chat
# routing from ever selecting an embedding model; supports_embeddings=True
# is what `/embeddings/models` and the embeddings route filter on.


# Resolve every import-time lifecycle check against one instant, even when
# construction crosses a retirement. Request-time lookups keep their live clock.
logger = logging.getLogger(__name__)
CATALOG_RESOLVED_AT: datetime = provider_lifecycle._utc_now()

_EMBEDDING_MODELS = _embedding_models()
_DECISION_MODELS = _decision_models()


_INGESTED_MODELS, _INGESTED_ENDPOINTS = _ingested_models_and_endpoints(
    at=CATALOG_RESOLVED_AT,
)


def _red_dolphin_settlement_route() -> tuple[Model, ModelEndpoint]:
    # A pre-rename authorization must keep its original $0.01/M rate, even
    # if the sponsored successor expires or disappears before settlement.
    rate = 10_000
    tiers = _flat_tier(rate, rate, None)
    model = Model(
        id=STEALTH_RED_DOLPHIN, name="Red Dolphin", provider="stealth",
        upstream_id=STEALTH_RED_DOLPHIN, context_length=262_144, byok_available=False,
        supported_parameters=("max_tokens",),
        prompt_price_microdollars_per_million_tokens=rate,
        completion_price_microdollars_per_million_tokens=rate,
        published_prompt_price_microdollars_per_million_tokens=rate,
        published_completion_price_microdollars_per_million_tokens=rate,
        price_tiers=tiers, published_price_tiers=tiers,
    )
    return model, replace(
        _endpoint(model, usage_type="Credits"), supported_parameters=model.supported_parameters,
        price_tiers=tiers, published_price_tiers=tiers, max_completion_tokens=262_144,
    )


# Old holds can outlive a provider's listing. Keep their exact model and
# endpoint outside MODELS and MODEL_ENDPOINTS, even for the last host.
DELISTED_CHAT_SETTLEMENT_ROUTES: dict[str, tuple[Model, ModelEndpoint]] = {
    f"{STEALTH_RED_DOLPHIN}@stealth/prepaid": _red_dolphin_settlement_route(),
}
# The same for rows held for another reason. Their tariff can change while
# held, so by itself it prices no settlement: a refund charges nothing, and a
# settlement needs the prices its authorization froze, or its fingerprint of the
# very price that the row has (stage_d.was_sold_at). Credential-gated chat
# routes dropped in this region by apply_gateway_admission_holds go here too, and
# so does every route, chat or not, that ended on its announced retirement date
# (_archive_retired): requests authorized before the date finish after it.
HELD_CHAT_SETTLEMENT_ROUTES: dict[str, tuple[Model, ModelEndpoint]] = {}
_SUPPLEMENTAL_MODELS, _SUPPLEMENTAL_ENDPOINTS = _supplemental_provider_models_and_endpoints(
    at=CATALOG_RESOLVED_AT, delisted=DELISTED_CHAT_SETTLEMENT_ROUTES,
    held=HELD_CHAT_SETTLEMENT_ROUTES,
)
_HELD_DECISION_MODELS, _HELD_DECISION_ENDPOINTS = _supplemental_provider_models_and_endpoints(
    at=CATALOG_RESOLVED_AT, held_decisions_only=True,
)
# The OpenRouter ingest snapshot is the primary catalog. Provider-native
# supplements add exact routes from providers whose live model API is
# ahead of OpenRouter's endpoint feed. Pricing across both paths goes
# through the same `cost × 1.055, $0.01/M floor` formula.
MODELS.update(_INGESTED_MODELS)
for _model_id, _model in _HELD_DECISION_MODELS.items():
    MODELS.setdefault(_model_id, _model)
for _model_id, _model in _SUPPLEMENTAL_MODELS.items():
    _existing_model = MODELS.get(_model_id)
    if _existing_model is None or (_model.supports_decide and not _model.supports_chat):
        # A callable hosted decision route is authoritative over an older
        # snapshot's chat classification of the same weights.
        MODELS[_model_id] = _model
        continue
    # A provider-native catalog may advertise a capability before the shared
    # snapshot does. Preserve the primary catalog's pricing/name while taking
    # the union of capabilities verified by callable provider routes.
    MODELS[_model_id] = replace(
        _existing_model,
        input_modalities=tuple(
            dict.fromkeys((*_existing_model.input_modalities, *_model.input_modalities))
        ),
        output_modalities=_merged_output_modalities(_existing_model, _model),
    )

# Archimedes is a one-model private proxy. Clone the canonical model after
# native manifests have merged so context, capabilities, cache pricing, and
# future price refreshes remain byte-for-byte aligned with Mistral Large.
# Like a named decision model below, it is simply not offered while its backing
# model is gone: indexing MODELS here stopped the whole control plane from
# starting when a provider delisted one model.
def archimedes_model(backing: Model) -> Model:
    """The catalog entry for Archimedes 1.0: Mistral's flagship under a private name."""
    return replace(
        backing,
        id=ARCHIMEDES_1_0_MODEL_ID,
        name="TrustedRouter Archimedes 1.0",
        provider="trustedrouter",
        upstream_id=None,
        prepaid_available=True,
        byok_available=False,
        hidden_public_metadata=True,
    )


_archimedes_backing_model = MODELS.get(ARCHIMEDES_1_0_BACKING_MODEL_ID)
if _archimedes_backing_model is not None:
    MODELS[ARCHIMEDES_1_0_MODEL_ID] = archimedes_model(_archimedes_backing_model)
# A named decision model is a one-model private proxy like Archimedes, but a
# DECISION model: it answers POST /v1/decide only, and only on its pinned host
# chain. Prices are filled in below, once endpoints exist, from that chain
# rather than from the backing model's cheapest host.
#
# This runs at import, and the catalog it reads is refreshed hourly without a
# human in the loop. If a backing model ever left the catalog altogether, a
# bare MODELS[...] here would stop the whole control plane from starting over
# one model. Without its backing model a name simply is not offered: authorize
# answers "unknown model" for it and everything else serves.
def named_decision_model(named: NamedDecisionModel, backing: Model) -> Model:
    """The catalog entry for a name: its backing model, answering decide only."""
    return replace(
        backing,
        id=named.id,
        name=named.name,
        provider="trustedrouter",
        upstream_id=None,
        supports_messages=False,
        supports_decide=True,
        input_modalities=("text",),
        output_modalities=("decision",),
        # What POST /v1/decide takes for a name, not the backing chat model's
        # parameter list: tools, temperature and the rest mean nothing here, and
        # the exact list is a fingerprint of the model behind the name.
        supported_parameters=("max_tokens", "reasoning"),
        prepaid_available=True,
        byok_available=False,
        hidden_public_metadata=True,
    )


for _named in NAMED_DECISION_MODELS:
    _named_backing_model = MODELS.get(_named.backing_model_id)
    if _named_backing_model is None:
        continue
    MODELS[_named.id] = named_decision_model(_named, _named_backing_model)
# Embedding models override any snapshot/supplemental collision: the
# hand-curated embedding entry (input-only pricing, supports_embeddings) is
# authoritative for these IDs. Merge BEFORE `_build_endpoints` so each gets
# its Credits + BYOK endpoints synthesized.
for _model_id, _model in _EMBEDDING_MODELS.items():
    MODELS[_model_id] = _model
# Hosted decision models: same contract as embeddings (hand-curated entry is
# authoritative, merged before `_build_endpoints`).
for _model_id, _model in _DECISION_MODELS.items():
    MODELS[_model_id] = _model

# Video generation is a separate asynchronous product surface. These models
# are deliberately not inferred from the text-model snapshot: each entry is
# backed by a provider-native video queue that the attested gateway knows how
# to quote, submit, poll, and clean up. Token prices are zero because billing
# uses the provider's per-job quote as a fixed integer-microdollar charge.
_VIDEO_MODELS: dict[str, Model] = {
    "bytedance/seedance-2.5": Model(
        id="bytedance/seedance-2.5",
        name="ByteDance Seedance 2.5",
        provider="venice",
        context_length=15_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image", "audio"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "bytedance/seedance-2.0": Model(
        id="bytedance/seedance-2.0",
        name="ByteDance Seedance 2.0",
        provider="venice",
        context_length=10_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image", "audio", "video"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "bytedance/seedance-2.0-fast": Model(
        id="bytedance/seedance-2.0-fast",
        name="ByteDance Seedance 2.0 Fast",
        provider="venice",
        context_length=10_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image", "audio", "video"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "lightricks/ltx-2.3": Model(
        id="lightricks/ltx-2.3",
        name="Lightricks LTX 2.3",
        provider="ltx",
        context_length=5_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "lightricks/ltx-2.3-fast": Model(
        id="lightricks/ltx-2.3-fast",
        name="Lightricks LTX 2.3 Fast",
        provider="ltx",
        context_length=5_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "google/gemini-omni-flash": Model(
        id="google/gemini-omni-flash",
        name="Google Gemini Omni Flash",
        provider="venice",
        context_length=1_048_576,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "minimax/hailuo-3": Model(
        id="minimax/hailuo-3",
        name="MiniMax Hailuo 3 (H3)",
        provider="minimax",
        context_length=7_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image", "audio", "video"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "sand-ai/magi-2": Model(
        id="sand-ai/magi-2",
        name="Sand AI MAGI-2",
        provider="fal",
        context_length=15_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image", "audio", "video"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "minimax/h3-max": Model(
        id="minimax/h3-max",
        name="MiniMax H3 Max",
        provider="fal",
        context_length=10_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "google/veo-3.1": Model(
        id="google/veo-3.1",
        name="Google Veo 3.1",
        provider="google-ai-studio",
        context_length=2_500,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "google/veo-3.1-fast": Model(
        id="google/veo-3.1-fast",
        name="Google Veo 3.1 Fast",
        provider="google-ai-studio",
        context_length=2_500,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "openai/sora-2": Model(
        id="openai/sora-2",
        name="OpenAI Sora 2",
        provider="openai",
        context_length=2_500,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "openai/sora-2-pro": Model(
        id="openai/sora-2-pro",
        name="OpenAI Sora 2 Pro",
        provider="openai",
        context_length=2_500,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "runway/gen-4.5": Model(
        id="runway/gen-4.5",
        name="Runway Gen-4.5",
        provider="runway",
        context_length=1_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "kling/v3-pro": Model(
        id="kling/v3-pro",
        name="Kling Video 3.0 Pro",
        provider="kling",
        context_length=3_072,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "kling/o3-pro": Model(
        id="kling/o3-pro",
        name="Kling Video 3.0 Omni Pro",
        provider="kling",
        context_length=3_072,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "alibaba/wan-2.7": Model(
        id="alibaba/wan-2.7",
        name="Alibaba Wan 2.7",
        provider="alibaba",
        context_length=5_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "x-ai/grok-imagine-video": Model(
        id="x-ai/grok-imagine-video",
        name="xAI Grok Imagine Video",
        provider="grok",
        context_length=10_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "shengshu/vidu-q3": Model(
        id="shengshu/vidu-q3",
        name="ShengShu Vidu Q3",
        provider="venice",
        context_length=2_500,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "pixverse/c1": Model(
        id="pixverse/c1",
        name="PixVerse C1",
        provider="venice",
        context_length=2_500,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "decart/lucy-2.5": Model(
        id="decart/lucy-2.5",
        name="Decart Lucy 2.5",
        provider="decart",
        context_length=10_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image", "video"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "decart/lucy-vton-3.5": Model(
        id="decart/lucy-vton-3.5",
        name="Decart Lucy VTON 3.5",
        provider="decart",
        context_length=10_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image", "video"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
    "decart/lucy-restyle-2": Model(
        id="decart/lucy-restyle-2",
        name="Decart Lucy Restyle 2",
        provider="decart",
        context_length=10_000,
        supports_chat=False,
        supports_video=True,
        input_modalities=("text", "image", "video"),
        output_modalities=("video",),
        prepaid_available=True,
        byok_available=False,
    ),
}
MODELS.update(_VIDEO_MODELS)

_RETIRED_SPEECH_MODELS: dict[str, Model] = {}
for _speech in SPEECH_MODELS.values():
    # Speech routes honor scheduled retirements like video routes: a retired
    # single-provider speech model is not listed with a dead route.
    _speech_retired = provider_model_retired(
        _speech.provider, _speech.id, _speech.upstream_id, at=CATALOG_RESOLVED_AT,
    )
    if _speech.provider == "azure":
        # Foundry chat agreements must not silently extend to Speech preview.
        _MODEL_PROVIDER_PRIVACY_OVERRIDES[(_speech.id, "azure")] = ModelProviderPrivacyOverride(
            privacy_tier=0, provider_zero_data_retention=False,
            provider_confidential_compute=False, provider_e2ee=False,
            provider_policy="Azure Speech MAI preview; no route-specific ZDR commitment verified.",
            provider_policy_url="https://learn.microsoft.com/en-us/azure/ai-services/speech-service/mai-voices",
        )
    if _speech.provider in {"deepinfra", "minimax"} or _speech.id in GCP_NATIVE_SPEECH:
        _MODEL_PROVIDER_PRIVACY_OVERRIDES[(_speech.id, _speech.provider)] = ModelProviderPrivacyOverride(
            privacy_tier=0, provider_zero_data_retention=False,
            provider_confidential_compute=False, provider_e2ee=False,
            provider_policy="No verified audio-specific retention commitment.", provider_policy_url=_speech.pricing_source,
        )
    (_RETIRED_SPEECH_MODELS if _speech_retired else MODELS)[_speech.id] = Model(
        id=_speech.id, name=_speech.name, provider=_speech.provider,
        upstream_id=_speech.upstream_id, context_length=8192 if _speech.token_billed else 0,
        supports_chat=False, supports_messages=False,
        output_modalities=("audio",) if _speech.music else ("speech",), prepaid_available=True, byok_available=False,
        supported_parameters=("response_format",) if _speech.music else ("voice", "response_format", "speed"),
        prompt_price_microdollars_per_million_tokens=customer_fixed_price_microdollars(_speech.input_token_cost),
        completion_price_microdollars_per_million_tokens=customer_fixed_price_microdollars(_speech.output_token_cost),
        published_prompt_price_microdollars_per_million_tokens=customer_fixed_price_microdollars(_speech.input_token_cost),
        published_completion_price_microdollars_per_million_tokens=customer_fixed_price_microdollars(_speech.output_token_cost),
        documentation=ModelDocumentation(
            description=(
                "Generate one original instrumental track. Billed per track, not per second." if _speech.music
                else "Text-to-speech, billed from reported text input and audio output tokens." if _speech.token_billed
                else "Text-to-speech, billed per UTF-8 input byte." if _speech.cost_microdollars_per_million_bytes
                else "Text-to-speech, billed per request over an attested connection." if _speech.request_cost_microdollars
                else "Text-to-speech, billed per input character, not per token."
            ),
            input_format="POST /v1/audio/music with model and input (a music description)." if _speech.music else "POST /v1/audio/speech with model, input (text), voice, and response_format.",
            output_format="Raw audio bytes. Errors are JSON. See supported response_formats.",
            example_input=('{"model":"' + _speech.id + '","input":"Original ambient piece with sparse glass percussion."}' if _speech.music
                           else '{"model":"' + _speech.id + '","input":"Hello!","voice":"' + _speech.voices[0] + '","response_format":"' + _speech.formats[0] + '"}'),
            example_output="Binary audio, not a JSON envelope.",
        ),
    )

for _transcription in TRANSCRIPTION_MODELS.values():
    if _transcription.provider not in {"tinfoil", "privatemode"}:
        # Text-provider agreements do not establish audio-specific retention.
        _MODEL_PROVIDER_PRIVACY_OVERRIDES[(_transcription.id, _transcription.provider)] = ModelProviderPrivacyOverride(
            privacy_tier=0, provider_zero_data_retention=False,
            provider_confidential_compute=False, provider_e2ee=False,
            provider_policy="Audio-specific retention commitments have not been verified.",
            provider_policy_url=_transcription.pricing_source,
        )
    MODELS[_transcription.id] = Model(
        id=_transcription.id, name=_transcription.name, provider=_transcription.provider,
        upstream_id=_transcription.upstream_id, context_length=32768 if _transcription.token_billed else 0,
        supports_chat=False, supports_messages=False,
        input_modalities=("audio",), output_modalities=("transcription",),
        prepaid_available=True, byok_available=False,
        prompt_price_microdollars_per_million_tokens=customer_fixed_price_microdollars(_transcription.input_token_cost),
        completion_price_microdollars_per_million_tokens=customer_fixed_price_microdollars(_transcription.output_token_cost),
        published_prompt_price_microdollars_per_million_tokens=customer_fixed_price_microdollars(_transcription.input_token_cost),
        published_completion_price_microdollars_per_million_tokens=customer_fixed_price_microdollars(_transcription.output_token_cost),
        supported_parameters=(("response_format",) if _transcription.basic_batch else ("language", "response_format"))
        + (("timestamp_granularities",) if "verbose_json" in _transcription.response_formats else ()),
        documentation=ModelDocumentation(
            description="File transcription, billed from reported audio input and text output tokens." if _transcription.token_billed else "File transcription, billed per request or audio duration, not text tokens.",
            input_format=("POST /v1/audio/transcriptions with multipart file or base64 input_audio, and model. "
                          + ("Mono PCM WAV or MP3, at most 7 MiB and 59 seconds." if _transcription.provider == "google-cloud-speech"
                             else "PCM WAV or MP3, at most 7 MiB and ten minutes.")),
            output_format="JSON text and usage; verbose_json adds supported timestamps." if "verbose_json" in _transcription.response_formats else "JSON text and usage. Timestamps are not supported.",
            example_input='{"model":"' + _transcription.id + '","input_audio":{"data":"<base64>","format":"wav"}}',
            example_output='{"text":"Hello","usage":{"seconds":1,"cost":0.01}}',
        ),
    )

MODELS[FETCH_MODEL_ID] = Model(
    id=FETCH_MODEL_ID, name="DeepSeek Fetch", provider="deepseek", upstream_id="fetch",
    context_length=0, supports_chat=False, supports_messages=False,
    prepaid_available=True, byok_available=False,
    request_price_microdollars=FETCH_PRICE_MICRODOLLARS,
    documentation=ModelDocumentation(
        description="Fetch a public web page as Markdown. Billed per successful nonempty response, not tokens.",
        input_format='POST /v1/tools/fetch with {"url":"https://example.com"}.',
        output_format='JSON {"title":"...","content":"..."}. Billing is reported in response headers.',
        example_input='{"url":"https://example.com"}',
        example_output='{"title":"Example Domain","content":"# Example Domain"}',
    ),
)
_MODEL_PROVIDER_PRIVACY_OVERRIDES[(FETCH_MODEL_ID, "deepseek")] = ModelProviderPrivacyOverride(
    privacy_tier=0, provider_zero_data_retention=False,
    provider_confidential_compute=False, provider_e2ee=False,
    provider_policy="Standalone web fetching; no ZDR or confidential-inference commitment verified.",
    provider_policy_url=FETCH_PRICING_SOURCE,
)

MODEL_ENDPOINTS: dict[str, ModelEndpoint] = _build_endpoints(MODELS)
_juice_visible = design_billing.purchases_enabled()
_juice_prompt_per_million = design_billing.JUICE_V1.prompt_microdollars * 1_000_000
_juice_completion_per_million = design_billing.JUICE_V1.completion_microdollars * 1_000_000
PROVIDERS[design_billing.PROVIDER] = Provider(
    slug=design_billing.PROVIDER, name="Juice by MagicPath", supports_chat=False,
    supports_prepaid=True, supports_byok=False, internal_only=not _juice_visible,
    provider_zero_data_retention=False, provider_confidential_compute=False, provider_e2ee=False,
    provider_policy="Juice stores design jobs and hosted assets until deletion.",
    provider_policy_url="https://tryjuice.ai/platform/docs/errors-and-limits",
)
JUICE_MODEL = Model(
    id=design_billing.MODEL, name="Juice 1", upstream_id="juice-1", provider=design_billing.PROVIDER,
    context_length=0, supports_chat=False, supports_messages=False, prepaid_available=True,
    byok_available=False, input_modalities=("text",), output_modalities=("html",),
    prompt_price_microdollars_per_million_tokens=_juice_prompt_per_million,
    published_prompt_price_microdollars_per_million_tokens=_juice_prompt_per_million,
    completion_price_microdollars_per_million_tokens=_juice_completion_per_million,
    published_completion_price_microdollars_per_million_tokens=_juice_completion_per_million,
    documentation=ModelDocumentation(
        description="Asynchronous HTML design generation. Generated images are billed separately; hosted assets and designs are retained by Juice.",
        input_format="POST /v1/designs with an Idempotency-Key header, model and prompt.",
        output_format="Poll the returned job URL. Retrieve completed HTML and assets as untrusted JSON from the artifacts URL.",
        example_input='{"model":"magicpath/juice-1","prompt":"A minimal blue business card"}',
        example_output='{"id":"design_...","status":"pending","polling_url":"/v1/designs/design_..."}',
    ),
)
JUICE_ENDPOINT = ModelEndpoint(
    id=design_billing.ENDPOINT, model_id=design_billing.MODEL, provider=design_billing.PROVIDER,
    upstream_id="juice-1", usage_type="Credits", input_modalities=("text",),
    prompt_price_microdollars_per_million_tokens=_juice_prompt_per_million,
    completion_price_microdollars_per_million_tokens=_juice_completion_per_million,
)
if _juice_visible:
    MODELS[JUICE_MODEL.id] = JUICE_MODEL
    MODEL_ENDPOINTS[JUICE_ENDPOINT.id] = JUICE_ENDPOINT
MODELS[POLYPHEMUS_MODEL_ID] = Model(
    id=POLYPHEMUS_MODEL_ID,
    name="Polyphemus 1.0",
    provider="telluvian",
    context_length=65_536,
    # Internal selector admission uses the shared text routing machinery.
    # Public chat capability is disabled by offers_chat; only Responses enters.
    supports_messages=False,
    prepaid_available=True,
    byok_available=False,
    prompt_price_microdollars_per_million_tokens=SELECTOR_PROMPT_MICRODOLLARS_PER_MILLION,
    published_prompt_price_microdollars_per_million_tokens=SELECTOR_PROMPT_MICRODOLLARS_PER_MILLION,
    documentation=ModelDocumentation(
        description=(
            "TrustedRouter selects a model for your task, then runs it. "
            "Responses API only. Open privacy tier, not ZDR or Verified. "
            "$0.05 per million selector prompt tokens plus the selected model's "
            "normal token charges; generation is not free. Selector tokens are "
            "estimated from the serialized conversation and tools (UTF-8 bytes / 4, "
            "rounded down, minimum one token), not measured selector usage. "
            "Selector charges use normal microdollar rounding, minimum $0.000001. "
            "If selection fails, trustedrouter/auto handles the request without a selector fee."
        ),
        input_format=(
            "POST /v1/responses with text input and optional function tools. "
            "Generate a fresh UUID per conversation, then reuse the same session_id "
            "and API key across conversation turns for "
            "cache-aware model selection; send the conversation history on each turn. "
            "Omit session_id for independent one-shot requests. Routing sessions "
            "expire after one hour of inactivity. This does not pin a provider "
            "or guarantee a cache hit."
        ),
        output_format="A standard Responses response or event stream with cost breakdown.",
        example_input='{"model":"trustedrouter/polyphemus-1.0","input":"What is the capital of France?"}',
        example_output='{"model":"trustedrouter/polyphemus-1.0","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"Paris."}]}]}',
    ),
)
_polyphemus_endpoint = _endpoint(MODELS[POLYPHEMUS_MODEL_ID], usage_type="Credits")
MODEL_ENDPOINTS[_polyphemus_endpoint.id] = _polyphemus_endpoint
MODEL_ENDPOINTS.update(_INGESTED_ENDPOINTS)
for _endpoint_id, _supplemental_endpoint in _SUPPLEMENTAL_ENDPOINTS.items():
    _previous_endpoint = MODEL_ENDPOINTS.get(_endpoint_id)
    if not _supplemental_endpoint.context_length and _previous_endpoint is not None:
        _supplemental_endpoint = replace(
            _supplemental_endpoint, context_length=_previous_endpoint.context_length,
        )
    if _supplemental_endpoint.max_completion_tokens is None and _previous_endpoint is not None:
        _supplemental_endpoint = replace(
            _supplemental_endpoint, max_completion_tokens=_previous_endpoint.max_completion_tokens,
        )
    MODEL_ENDPOINTS[_endpoint_id] = _supplemental_endpoint
# A hosted decision model's vendor route came from `_build_endpoints`; its
# fallback hosts (same model, different upstream id and price) are explicit.
MODEL_ENDPOINTS.update(_decision_fallback_endpoints(_DECISION_MODELS))


def _install_deepseek_v4_pro_release_routes() -> dict[str, int]:
    """Install honest release-specific leaves for immutable combo presets.

    DeepSeek's API accepts only ``deepseek-v4-pro``. Its official model page
    identifies that rolling upstream as build 0813 as of 2026-08-13. Additional
    providers enter the immutable 0813 leaf only when their provider-native
    catalog exposes that exact release ID. The 0423 leaf is cloned only from
    snapshot endpoints explicitly labeled 20260423 and excludes the now rolling
    first-party route.

    This runs at import, and the catalog it reads is refreshed hourly without a
    human in the loop, so it must never raise: one provider delisting one
    release route would otherwise stop the whole control plane from starting.
    A leaf whose required routes are gone is not offered at all (authorize
    answers "unknown model" for it), never offered on a different route set.

    Returns each 20260423-labeled host and the window it lists.
    """
    base = MODELS.get("deepseek/deepseek-v4-pro")
    historical: list[ModelEndpoint] = []
    historical_windows: dict[str, int] = {}
    current: ModelEndpoint | None = None
    baseten_current: ModelEndpoint | None = None
    fireworks_current: ModelEndpoint | None = None
    if base is not None:
        snapshot = json.loads(_INGEST_PATH.read_text())
        for model in snapshot.get("models", []):
            if model.get("id") != base.id:
                continue
            for endpoint in model.get("endpoints", []):
                slug = str(endpoint.get("tr_provider_slug") or "")
                if "20260423" in str(endpoint.get("name") or "") and slug != "deepseek":
                    historical_windows[slug] = max(
                        historical_windows.get(slug, 0),
                        _context_window(endpoint.get("context_length")),
                    )
        historical = [
            endpoint
            for endpoint in _INGESTED_ENDPOINTS.values()
            if endpoint.model_id == base.id
            and endpoint.usage_type == "Credits"
            and endpoint.provider in historical_windows
        ]
        current = MODEL_ENDPOINTS.get(f"{base.id}@deepseek/prepaid")
        baseten_current = MODEL_ENDPOINTS.get(
            f"{DEEPSEEK_V4_PRO_0813_MODEL_ID}@baseten/prepaid"
        )
        fireworks_current = MODEL_ENDPOINTS.get(
            f"{DEEPSEEK_V4_PRO_0813_MODEL_ID}@fireworks/prepaid"
        )
        doubleword_current = MODEL_ENDPOINTS.get(
            f"{DEEPSEEK_V4_PRO_0813_MODEL_ID}@doubleword/prepaid"
        )

    # Versioned release IDs are immutable Credits-only products. The hourly
    # provider manifests may discover matching native IDs later, but those
    # supplemental rows must not silently add BYOK routes or alter the route
    # set behind an already-published version. Nor may a manifest row offer
    # the release on its own when the leaf below is not installed.
    for endpoint_id, endpoint in tuple(MODEL_ENDPOINTS.items()):
        if endpoint.model_id in {
            DEEPSEEK_V4_PRO_0423_MODEL_ID,
            DEEPSEEK_V4_PRO_0813_MODEL_ID,
        }:
            del MODEL_ENDPOINTS[endpoint_id]
    MODELS.pop(DEEPSEEK_V4_PRO_0423_MODEL_ID, None)
    MODELS.pop(DEEPSEEK_V4_PRO_0813_MODEL_ID, None)
    if base is None:
        return historical_windows

    def install(
        model_id: str,
        name: str,
        sources: list[ModelEndpoint],
    ) -> None:
        prompt = min(endpoint.prompt_price_microdollars_per_million_tokens for endpoint in sources)
        completion = min(
            endpoint.completion_price_microdollars_per_million_tokens for endpoint in sources
        )
        cheapest = min(
            sources,
            key=lambda endpoint: endpoint.prompt_price_microdollars_per_million_tokens,
        )
        MODELS[model_id] = replace(
            base,
            id=model_id,
            name=name,
            prepaid_available=True,
            byok_available=False,
            prompt_price_microdollars_per_million_tokens=prompt,
            completion_price_microdollars_per_million_tokens=completion,
            published_prompt_price_microdollars_per_million_tokens=prompt,
            published_completion_price_microdollars_per_million_tokens=completion,
            price_tiers=cheapest.price_tiers,
            published_price_tiers=cheapest.published_price_tiers,
        )
        for source in sources:
            endpoint_id = f"{model_id}@{source.provider}/prepaid"
            MODEL_ENDPOINTS[endpoint_id] = replace(
                source,
                id=endpoint_id,
                model_id=model_id,
            )

    if historical:
        install(
            DEEPSEEK_V4_PRO_0423_MODEL_ID,
            "DeepSeek V4 Pro 0423",
            historical,
        )
    fireworks_required = not provider_model_retired(
        "fireworks", DEEPSEEK_V4_PRO_0813_MODEL_ID, at=CATALOG_RESOLVED_AT
    )
    if (
        current is not None
        and baseten_current is not None
        and (fireworks_current is not None or not fireworks_required)
    ):
        install(
            DEEPSEEK_V4_PRO_0813_MODEL_ID,
            "DeepSeek V4 Pro 0813",
            [current, baseten_current]
            + ([fireworks_current] if fireworks_current is not None else [])
            + ([doubleword_current] if doubleword_current is not None
               and doubleword_current.provider == "doubleword"
               and doubleword_current.usage_type == "Credits"
               and doubleword_current.upstream_id == "deepseek-ai/DeepSeek-V4-Pro-0813" else []),
        )
    return historical_windows


def _settle_deepseek_v4_pro_0423_leaf(host_windows: dict[str, int]) -> None:
    """The 0423 leaf's routes are final only after the provider filters, so
    this runs after them. A leaf with no route left is not offered, as the
    installer does not offer one with none to clone. Otherwise, since it
    excludes the rolling first-party route, it advertises the largest window
    its own routes' hosts list, not the rolling model's; with none listed it
    keeps the rolling model's."""
    model = MODELS.get(DEEPSEEK_V4_PRO_0423_MODEL_ID)
    if model is None:
        return
    hosts = [
        endpoint.provider
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.model_id == DEEPSEEK_V4_PRO_0423_MODEL_ID
    ]
    if not hosts:
        del MODELS[DEEPSEEK_V4_PRO_0423_MODEL_ID]
        return
    window = max(host_windows.get(host, 0) for host in hosts)
    if window:
        MODELS[DEEPSEEK_V4_PRO_0423_MODEL_ID] = replace(model, context_length=window)


_DEEPSEEK_V4_PRO_0423_HOST_WINDOWS = _install_deepseek_v4_pro_release_routes()

_NATIVE_VIDEO_UPSTREAM_IDS = {
    "lightricks/ltx-2.3": (("ltx", "ltx-2-3-pro"),),
    "lightricks/ltx-2.3-fast": (("ltx", "ltx-2-3-fast"),),
    "minimax/hailuo-3": (
        ("atlas-cloud", "minimax/h3/text-to-video"),
    ),
    "minimax/h3-max": (("fal", "minimax/h3-max/text-to-video"),),
    "sand-ai/magi-2": (("fal", "sand-ai/magi-2/text-to-video"),),
    # Vertex serves the GA Veo 3.1 models directly. AI Studio's preview ids
    # retire on 2026-10-22 (provider_lifecycle) and drop out then.
    "google/veo-3.1": (
        ("google-vertex", "veo-3.1-generate-001"),
        ("google-ai-studio", "veo-3.1-generate-preview"),
    ),
    "google/veo-3.1-fast": (
        ("google-vertex", "veo-3.1-fast-generate-001"),
        ("google-ai-studio", "veo-3.1-fast-generate-preview"),
    ),
    "alibaba/wan-2.7": (("alibaba", "wan2.7-t2v"),),
    "x-ai/grok-imagine-video": (("grok", "grok-imagine-video"),),
    "runway/gen-4.5": (("runway", "gen4.5"),),
    "openai/sora-2": (("openai", "sora-2"),),
    "openai/sora-2-pro": (("openai", "sora-2-pro"),),
    "kling/v3-pro": (("kling", "kling-3.0"),),
    "kling/o3-pro": (("kling", "kling-3.0-omni"),),
    "decart/lucy-2.5": (("decart", "lucy-2.5"),),
    "decart/lucy-vton-3.5": (("decart", "lucy-vton-3.5"),),
    "decart/lucy-restyle-2": (("decart", "lucy-restyle-2"),),
}
# A video takes minutes to make, so a job can finish on a release that no longer
# sells its route. It settles or refunds with these.
_WITHDRAWN_VIDEO_ENDPOINTS: dict[str, ModelEndpoint] = {}
for _model_id, _native_routes in _NATIVE_VIDEO_UPSTREAM_IDS.items():
    for _provider_slug, _upstream_id in _native_routes:
        # Video routes honor scheduled retirements like every other route.
        _withdrawn = provider_model_retired(_provider_slug, _model_id, _upstream_id, at=CATALOG_RESOLVED_AT)
        _endpoint_id = f"{_model_id}@{_provider_slug}/prepaid"
        (_WITHDRAWN_VIDEO_ENDPOINTS if _withdrawn else MODEL_ENDPOINTS)[_endpoint_id] = ModelEndpoint(
            id=_endpoint_id,
            model_id=_model_id,
            provider=_provider_slug,
            usage_type="Credits",
            upstream_id=_upstream_id,
        )
_unlisted_venice_videos = unlisted_videos()
for _model_id, _upstream_id in _VENICE_VIDEO_UPSTREAM_IDS.items():
    _withdrawn = _upstream_id in _unlisted_venice_videos or provider_model_retired(
        "venice", _model_id, _upstream_id, at=CATALOG_RESOLVED_AT
    )
    _endpoint_id = f"{_model_id}@venice/prepaid"
    (_WITHDRAWN_VIDEO_ENDPOINTS if _withdrawn else MODEL_ENDPOINTS)[_endpoint_id] = ModelEndpoint(
        id=_endpoint_id,
        model_id=_model_id,
        provider="venice",
        usage_type="Credits",
        upstream_id=_upstream_id,
    )

# --- Provider served-model allowlist -------------------------------------
# Our upstream accounts don't always match OpenRouter's provider→model map.
# Routing a model a provider doesn't actually host on our account returns an
# upstream error (the gateway surfaces it as a 502). When an allowlist is set
# for a provider, ONLY its listed models keep that provider's endpoints; routes
# for any other model on that provider are dropped before serving/routing.
#
# Cerebras and Together use their generated provider manifests as the
# authoritative prepaid allowlist. That keeps OpenRouter inventory from
# reintroducing unavailable routes while allowing a newly discovered official
# serverless model to become routable without another source-code allowlist.

# Inverse of the allowlist, but keyed by MODEL across ALL providers: specific
# prepaid (Credits) model ids that 502 on every provider that lists them, while
# every other model is kept. Use this for dead-everywhere models (an allowlist
# would force us to enumerate each provider's whole working set instead).
#
# OpenAI's GPT-5.4 line and the "-pro" tiers are closed models OpenAI does not
# serve on our key — verified 2026-06-04 via the gateway probe pinned to openai
# (gpt-5.5 => OK; gpt-5.4 / gpt-5.4-nano / gpt-5.4-pro / gpt-5.5-pro => 502).
# Because they are closed, no third-party prepaid host can serve them either:
# the snapshot's gmi endpoint for gpt-5.4-nano 502s too (verified). So drop
# their Credits routes on EVERY provider. (gpt-5.5 works and stays; BYOK routes
# are left intact as the customer's own responsibility.)

# Provider-keyed denylist: specific (provider, model) prepaid routes the
# OpenRouter snapshot lists but the provider's live API doesn't actually serve
# on our account — every one verified 502 pinned to that provider via the
# gateway probe, then cross-checked against the provider's own /models feed,
# 2026-06-04. Drop ONLY that provider's Credits route; the model still serves
# fine wherever it's real (its native provider and/or other hosts). Unlike the
# all-provider _UNSERVED_CREDITS_MODELS set, this is per provider, so a model
# that's dead on one host but healthy elsewhere keeps its working routes.
#
#   gmi      — open-weights GPU host; can't run the two closed models the
#              snapshot lists for it (anthropic/claude-opus-4.7, openai/gpt-5.5),
#              both of which serve fine on their native provider.
#   deepseek — DeepSeek-direct serves only deepseek-v4-flash/-v4-pro (its real
#              /models); the snapshot's chat-v3.1 and v3.2 routes 502.
#   nebius   — retired two older models still in the snapshot (gemma-2-2b-it,
#              Meta-Llama-3.1-8B-Instruct); its current /models has neither.
#   zai      — does not serve glm-4-32b or glm-4.7-flash (both absent from its
#              /models). NB: zai's glm-4.7 ALSO 502'd, but that was an ENCLAVE
#              model-id-map bug (zai serves glm-4.7 under the BARE id; the
#              enclave was sending "zai-glm-4.7") — fixed in quill-cloud-proxy
#              (zaiModelMap), so glm-4.7 is deliberately NOT dropped here.
#   gemini   — Google's Gemini API (closed gemini-* models) does NOT serve the
#              open-weights Gemma models on our key: every google/gemma-* route
#              pinned to gemini 502s (upstream_4xx), verified 2026-06-04. Gemma
#              is hosted by the open-weights providers (deepinfra/novita/parasail/
#              gmi/lightning), which work. gemini was ranked first for these, so
#              DEFAULT routing for Gemma was 502ing — drop gemini's Gemma routes.


# The weights are part of the measured GCP gateway, not the remote Hixtube
# pilot. Never merge a discovered provider into this first-party ID.
for _key in [key for key, ep in MODEL_ENDPOINTS.items() if ep.model_id in LOCAL_GATEWAY_MODELS]:
    del MODEL_ENDPOINTS[_key]
for _local_id, (_native, _local_endpoint) in LOCAL_GATEWAY_MODELS.items():
    _local_name, _description = {
        PEANUT_ID: ("Hixtube Peanut", (
            "Hixtube Peanut is a low-latency, high-throughput 15M-parameter model for testing "
            "API clients and streaming. It runs inside the TrustedRouter GCP gateway, without "
            "a network call to another provider. It is not reliable for factual answers or instructions."
        )),
        WALNUT_ID: ("Hixtube Walnut", (
            "Hixtube Walnut runs TinyBrainBot 53M Hybrid Instruct, a text model in pure 4-bit Q4_0, "
            "inside the TrustedRouter GCP gateway. It is intended for testing chat clients and "
            "streaming, not reliable factual answers or complex instructions."
        )),
    }[_local_id]
    MODELS[_local_id] = Model(
        id=_local_id, name=_local_name, provider="trustedrouter",
        upstream_id=_native, context_length=2048, max_completion_tokens=1024,
        supported_parameters=("max_tokens",), prepaid_available=True, byok_available=False,
        prompt_price_microdollars_per_million_tokens=_customer_price(0),
        completion_price_microdollars_per_million_tokens=_customer_price(0),
        published_prompt_price_microdollars_per_million_tokens=_customer_price(0),
        published_completion_price_microdollars_per_million_tokens=_customer_price(0),
        documentation=ModelDocumentation(
            description=_description,
            input_format="Plain text chat messages. Input and output share 2,048 tokens.",
            output_format="Text only, up to 1,024 tokens. No tools or structured output.",
            example_input="Once upon a time",
            example_output="There was a little house.",
        ),
    )
    MODEL_ENDPOINTS[_local_endpoint] = replace(
        _endpoint(MODELS[_local_id], usage_type="Credits"),
        input_modalities=("text",), supported_parameters=("max_tokens",), max_completion_tokens=1024,
    )
MODEL_ENDPOINTS = _apply_provider_manifest_expiry(MODEL_ENDPOINTS)
# Operator holds block new admissions, not settlement of already-authorized
# calls. Keep their last published tariffs outside every routable registry.
HELD_PREPAID_SETTLEMENT_ENDPOINTS = {
    identity: endpoint for identity, endpoint in MODEL_ENDPOINTS.items()
    if endpoint.usage_type == "Credits" and endpoint.provider in PREPAID_PROVIDER_HOLD_REASONS
}
HELD_PREPAID_SETTLEMENT_ENDPOINTS.update(_HELD_DECISION_ENDPOINTS)
HELD_PREPAID_SETTLEMENT_ENDPOINTS.update(_WITHDRAWN_VIDEO_ENDPOINTS)
# Closed-weight reseller routes are refused at admission for every usage type.
# Requests authorized by a control plane that still listed one must settle or
# refund at the tariff they were quoted, so archive them settlement-only. This
# is never read by admission, public model lists or routing snapshots.
CLOSED_WEIGHT_SETTLEMENT_ENDPOINTS = {
    identity: endpoint for identity, endpoint in MODEL_ENDPOINTS.items()
    if closed_weight_route_disallowed(endpoint.provider, endpoint.model_id)
}


def _archive_retired(models: dict[str, Model], endpoints: dict[str, ModelEndpoint]) -> None:
    """Keep the routes among these that have retired by date, for settlement only."""
    for identity, endpoint in endpoints.items():
        model = models.get(endpoint.model_id)
        if model is not None and provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=CATALOG_RESOLVED_AT,
        ):
            HELD_CHAT_SETTLEMENT_ROUTES.setdefault(
                identity, (model, replace(endpoint, catalog_valid_until=_EXPIRED_PROVIDER_MANIFEST)),
            )


def _retired_rerank_routes() -> tuple[dict[str, Model], dict[str, ModelEndpoint]]:
    models = _rerank_models(ended_by=CATALOG_RESOLVED_AT)
    return models, _build_endpoints(models)


def _archive_retired_catalog_rows() -> None:
    """The catalog readers leave a retired row out, so read them once more as if
    nothing had retired. No row that has ended is worth a process that does not
    start: a reader that fails on one leaves its routes unarchived."""
    before_any = datetime.min.replace(tzinfo=UTC)
    refused = set(_REFUSED_UNPRICED_ROWS)
    # The first to have a route keeps it. A manifest outranks the snapshot, but not
    # with a row on hold: a route of that name was then sold from the snapshot.
    readers: tuple[Callable[[], tuple[dict[str, Model], dict[str, ModelEndpoint]]], ...] = (
        lambda: _supplemental_provider_models_and_endpoints(
            at=before_any, ended_by=CATALOG_RESOLVED_AT, ended_held=False),
        lambda: _ingested_models_and_endpoints(at=before_any),
        lambda: _supplemental_provider_models_and_endpoints(
            at=before_any, ended_by=CATALOG_RESOLVED_AT, ended_held=True),
        _retired_rerank_routes,
    )
    for read in readers:
        try:
            _archive_retired(*read())
        except Exception:
            logger.exception("catalog.retired_routes_not_archived")
    # A retired row without a price is not news.
    _REFUSED_UNPRICED_ROWS.intersection_update(refused)


# Provider manifests outrank the snapshot, and both outrank the static rows.
_archive_retired_catalog_rows()
_archive_retired(MODELS, MODEL_ENDPOINTS)
_archive_retired(_RETIRED_SPEECH_MODELS, _build_endpoints(_RETIRED_SPEECH_MODELS))
MODEL_ENDPOINTS = _filter_unserved_provider_endpoints(
    MODEL_ENDPOINTS,
    explicit_model_ids=frozenset(_VIDEO_MODELS) | frozenset(SPEECH_MODELS) | frozenset(TRANSCRIPTION_MODELS) | {FETCH_MODEL_ID, design_billing.MODEL},
    at=CATALOG_RESOLVED_AT,
)
# A model whose only routes were closed-weight reseller routes stays known (so
# archived settlements still resolve it) but must not advertise availability.
_routed_model_ids = {endpoint.model_id for endpoint in MODEL_ENDPOINTS.values()}
for _closed_model_id in {
    endpoint.model_id for endpoint in CLOSED_WEIGHT_SETTLEMENT_ENDPOINTS.values()
} - _routed_model_ids:
    if _closed_model_id in MODELS:
        MODELS[_closed_model_id] = replace(
            MODELS[_closed_model_id], prepaid_available=False, byok_available=False,
        )
# Likewise a launch video model whose every route is held (x-ai/grok-imagine-
# video under xAI ZDR) stays known but claims no availability.
for _video_model_id in frozenset(_VIDEO_MODELS) - _routed_model_ids:
    if _video_model_id in MODELS:
        MODELS[_video_model_id] = replace(
            MODELS[_video_model_id], prepaid_available=False, byok_available=False,
        )
_settle_deepseek_v4_pro_0423_leaf(_DEEPSEEK_V4_PRO_0423_HOST_WINDOWS)

# Stock Ergo's public name must not depend on which native manifest was read first.
if "amazon/ergo" in MODELS:
    MODELS["amazon/ergo"] = replace(MODELS["amazon/ergo"], name="Amazon Ergo")

# Apply gateway rollout holds after every catalog source has merged and before
# capabilities are derived. An hourly refresh must not reintroduce held routes.
apply_gateway_admission_holds(MODELS, MODEL_ENDPOINTS, held=HELD_CHAT_SETTLEMENT_ROUTES)

# Normalize the completed route inventory before any routing or public reader
# sees it. Reviewed contracts update the declarations those readers share.
_endpoints_by_model: dict[str, list[ModelEndpoint]] = {}
for _endpoint_row in MODEL_ENDPOINTS.values():
    _endpoints_by_model.setdefault(_endpoint_row.model_id, []).append(_endpoint_row)
_before_normalization = {model_id: MODELS[model_id] for model_id in _endpoints_by_model}
for _model_id, _model_endpoints in _endpoints_by_model.items():
    MODELS[_model_id], _corrected_endpoints = normalize_request_capabilities(
        MODELS[_model_id], _model_endpoints,
    )
    MODEL_ENDPOINTS.update((endpoint.id, endpoint) for endpoint in _corrected_endpoints)
for _proxy_id, _backing_id in PRIVATE_PROXY_MODEL_TARGETS.items():
    if _proxy_id in MODELS and _backing_id in _before_normalization:
        # These models were cloned before routes existed. Carry over exactly
        # what normalization removed from the backing model, and nothing else:
        # a proxy such as a named decision model keeps its own declarations.
        _before, _after = _before_normalization[_backing_id], MODELS[_backing_id]
        _dropped = (
            set(_before.supported_parameters) - set(_after.supported_parameters)
        ) | (set(_before.input_modalities) - set(_after.input_modalities))
        _proxy = MODELS[_proxy_id]
        MODELS[_proxy_id] = replace(
            _proxy,
            supported_parameters=tuple(
                name for name in _proxy.supported_parameters if name not in _dropped
            ),
            input_modalities=tuple(
                value for value in _proxy.input_modalities if value not in _dropped
            ),
        )

# Copy listing aliases' routes after normalization: reviewed contracts are keyed
# by the alias's own id, so a copy made earlier lost what they grant (tools).
consolidate_model_routes(MODELS, MODEL_ENDPOINTS)
# Requests were authorized on those copies too, so a retired route keeps its own.
for _model, _endpoint_row in tuple(HELD_CHAT_SETTLEMENT_ROUTES.values()):
    if (_target := MODEL_LISTING_ALIASES.get(_model.id)) is not None and provider_model_retired(
        _endpoint_row.provider, _endpoint_row.model_id, _endpoint_row.upstream_id, at=CATALOG_RESOLVED_AT,
    ):
        _identity = f"{_target}@{_endpoint_row.id.rpartition('@')[2]}"
        HELD_CHAT_SETTLEMENT_ROUTES.setdefault(_identity, (
            replace(_model, id=_target), replace(_endpoint_row, id=_identity, model_id=_target),
        ))


def _has_confidential_route(model_id: str) -> bool:
    """A current Credits route at the confidential floor the gateway admits:
    what a plain Pool grade needs (token_auction.offerable applies the same rule).
    Retirement is judged at the build instant (the registry reads the lifecycle
    clock once); freshness on the catalog's own clock, as offerable does."""
    return any(
        ep.model_id == model_id
        and ep.usage_type == "Credits"
        and ep.catalog_is_current()
        and not provider_model_retired(ep.provider, ep.model_id, ep.upstream_id, at=CATALOG_RESOLVED_AT)
        and endpoint_meets_privacy_requirement(ep, PRIVACY_TIER_CONFIDENTIAL)
        and gateway_supports_floor(ep, (PRIVACY_TIER_CONFIDENTIAL,))
        for ep in MODEL_ENDPOINTS.values()
    )


# A Pool order in a plain grade that misses its deadline buys at the normal
# price through trustedrouter/<grade> with a confidential floor. When none of
# the grade's most-traded members has a confidential route, the pool also gets
# the grade's most-traded member that does, so that fallback still has a model.
for _tier_model_id, _grade_members in GRADE_MEMBERS.items():
    _tier_pool = TIER_MODEL_ORDERS[_tier_model_id]
    if not any(_has_confidential_route(member) for member in _tier_pool):
        _confidential = next(
            (m for m in _grade_members if m not in _tier_pool and _has_confidential_route(m)),
            None,
        )
        if _confidential is not None:
            TIER_MODEL_ORDERS[_tier_model_id] = (*_tier_pool, _confidential)


# Build tier aliases after ingestion and normalization so their context window
# follows their members. A provider delisting must not prevent startup; tests
# check the complete configured membership against the as-built catalog.
for _tier_model_id, _tier_model_order in TIER_MODEL_ORDERS.items():
    MODELS[_tier_model_id] = Model(
        id=_tier_model_id,
        # The top grade is called SOTA; its routing id stays trustedrouter/frontier.
        name=f"TrustedRouter {'SOTA' if _tier_model_id == FRONTIER_MODEL_ID else _tier_model_id.split('/', 1)[1].title()}",
        provider="trustedrouter",
        context_length=min(
            (MODELS[member].context_length for member in _tier_model_order if member in MODELS),
            default=0,
        ),
        supports_messages=False,
        prepaid_available=True,
        # Like Fast, the alias permits BYOK; routing selects eligible endpoints.
        byok_available=True,
    )


def _named_decision_model_with_chain_prices(model_id: str) -> Model:
    """Advertise what a named decision model can actually cost.

    The clone above inherited the backing model's headline price, which is its
    CHEAPEST host. A named decision model is pinned to a chain of fast hosts
    that cost more, and each request is billed at the rate of the host that
    served it -- so the honest public price is the most expensive host in the
    chain. Read from live endpoints so an hourly price refresh carries through.

    This runs at import, so it must never raise. Provider manifests refresh
    hourly without a human in the loop; if the preferred host delists the
    backing model, raising here would stop the WHOLE control plane from
    starting over one model's speed promise. Instead the model is priced from
    whichever chain hosts remain and keeps serving on them; with none left it is
    returned as it was, authorize finds no host in its chain, and that one model
    answers 503. That the preferred host still serves it is pinned where a
    human is told about it without an outage: in tests/test_decide_models.py.
    """
    model = MODELS[model_id]
    backing = PRIVATE_PROXY_MODEL_TARGETS[model_id]
    chain = NAMED_DECISION_MODEL_PROVIDERS[model_id]
    endpoints = [
        endpoint
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.model_id == backing and endpoint.provider in chain and not endpoint.is_byok
    ]
    if not endpoints:
        return model
    prompt = max(e.prompt_price_microdollars_per_million_tokens for e in endpoints)
    completion = max(e.completion_price_microdollars_per_million_tokens for e in endpoints)
    return replace(
        model,
        prompt_price_microdollars_per_million_tokens=prompt,
        completion_price_microdollars_per_million_tokens=completion,
        published_prompt_price_microdollars_per_million_tokens=prompt,
        published_completion_price_microdollars_per_million_tokens=completion,
        price_tiers=_flat_tier(prompt, completion, None),
        published_price_tiers=_flat_tier(prompt, completion, None),
    )


for _named_decision_model_id in NAMED_DECISION_MODEL_PROVIDERS:
    if _named_decision_model_id in MODELS:
        MODELS[_named_decision_model_id] = _named_decision_model_with_chain_prices(
            _named_decision_model_id
        )

# Operator-only POC tariff, approved 2026-10-13: Z.ai GLM-5.3-Flash's
# $0.15/$0.50 per million reference rate, NOT a verified Fortanix quote.
# No cache discount, automatic pool membership, public listing, or BYOK.
_fortanix_prompt = _customer_price(150_000)
_fortanix_completion = _customer_price(500_000)
_fortanix_tiers = _flat_tier(_fortanix_prompt, _fortanix_completion, None)
_fortanix_model = Model(
    id="trustedrouter/fortanix-test",
    name="Fortanix internal test",
    provider="fortanix",
    upstream_id="GLM-5.3-Flash",
    context_length=131_072,
    prepaid_available=True,
    byok_available=False,
    internal_only=True,
    prompt_price_microdollars_per_million_tokens=_fortanix_prompt,
    completion_price_microdollars_per_million_tokens=_fortanix_completion,
    published_prompt_price_microdollars_per_million_tokens=_fortanix_prompt,
    published_completion_price_microdollars_per_million_tokens=_fortanix_completion,
    price_tiers=_fortanix_tiers,
    published_price_tiers=_fortanix_tiers,
)
MODELS[_fortanix_model.id] = _fortanix_model
_fortanix_endpoint = ModelEndpoint(
    id=f"{_fortanix_model.id}@fortanix/prepaid",
    model_id=_fortanix_model.id,
    provider="fortanix",
    usage_type="Credits",
    upstream_id=_fortanix_model.upstream_id,
    input_modalities=("text",),
    prompt_price_microdollars_per_million_tokens=_fortanix_prompt,
    completion_price_microdollars_per_million_tokens=_fortanix_completion,
    published_prompt_price_microdollars_per_million_tokens=_fortanix_prompt,
    published_completion_price_microdollars_per_million_tokens=_fortanix_completion,
    price_tiers=_fortanix_tiers,
    published_price_tiers=_fortanix_tiers,
)
# Like video and speech routes, these honor scheduled lifecycle entries at
# import (Fortanix's temporary GLM-5.3-Flash suspension from 2026-11-27);
# endpoints_for_model applies the same entry at request time.
if not provider_model_retired(
    "fortanix", _fortanix_endpoint.model_id, _fortanix_endpoint.upstream_id, at=CATALOG_RESOLVED_AT
):
    MODEL_ENDPOINTS[_fortanix_endpoint.id] = _fortanix_endpoint
_archive_retired(MODELS, {_fortanix_endpoint.id: _fortanix_endpoint})

# A separate public ID keeps historical operator-only requests and benchmarks private.
_fortanix_public_model = replace(
    _fortanix_model,
    id=fortanix_launch.MODEL_ID,
    name="GLM 5.3 Flash (Fortanix)",
    context_length=fortanix_launch.CONTEXT_LENGTH,
    internal_only=False,
    supported_parameters=("max_tokens",),
    prompt_price_microdollars_per_million_tokens=fortanix_launch.RETAIL_MICRO_PER_M,
    completion_price_microdollars_per_million_tokens=fortanix_launch.RETAIL_MICRO_PER_M,
    published_prompt_price_microdollars_per_million_tokens=fortanix_launch.RETAIL_MICRO_PER_M,
    published_completion_price_microdollars_per_million_tokens=fortanix_launch.RETAIL_MICRO_PER_M,
    price_tiers=fortanix_launch.TIERS,
    published_price_tiers=fortanix_launch.TIERS,
    documentation=ModelDocumentation(
        description=(
            "GLM 5.3 Flash hosted by Fortanix in Santa Clara, California "
            "(operator-declared location). Managed-route ZDR. "
            f"Introductory pricing through {fortanix_launch.OFFER_END_LABEL}: "
            "$0.01 per million input tokens and $0.01 per million output tokens. "
            "The standard $0.000001 minimum per billed request and rounding apply."
        ),
        input_format="OpenAI-compatible chat completions with text messages; JSON or streaming.",
        output_format="Chat completion or server-sent events with token usage.",
        example_input='{"model":"fortanix/glm-5.3-flash","messages":[{"role":"user","content":"Hello"}],"max_tokens":256,"provider":{"only":["fortanix"],"allow_fallbacks":false}}',
        example_output='{"model":"fortanix/glm-5.3-flash","choices":[{"message":{"role":"assistant","content":"Hello!"}}]}',
    ),
)
MODELS[_fortanix_public_model.id] = _fortanix_public_model
_fortanix_public_endpoint = replace(
    _fortanix_endpoint,
    id=f"{fortanix_launch.MODEL_ID}@fortanix/prepaid",
    model_id=fortanix_launch.MODEL_ID,
    supported_parameters=("max_tokens",),
    prompt_price_microdollars_per_million_tokens=fortanix_launch.RETAIL_MICRO_PER_M,
    completion_price_microdollars_per_million_tokens=fortanix_launch.RETAIL_MICRO_PER_M,
    published_prompt_price_microdollars_per_million_tokens=fortanix_launch.RETAIL_MICRO_PER_M,
    published_completion_price_microdollars_per_million_tokens=fortanix_launch.RETAIL_MICRO_PER_M,
    price_tiers=fortanix_launch.TIERS,
    published_price_tiers=fortanix_launch.TIERS,
)
if not provider_model_retired(
    "fortanix",
    _fortanix_public_endpoint.model_id,
    _fortanix_public_endpoint.upstream_id,
    at=CATALOG_RESOLVED_AT,
):
    MODEL_ENDPOINTS[_fortanix_public_endpoint.id] = _fortanix_public_endpoint
_archive_retired(MODELS, {_fortanix_public_endpoint.id: _fortanix_public_endpoint})

# Rerank inference uses its dedicated authorization resolver. Rerank rows skip
# the chat build's filters, so apply the scheduled retirements here too.
_RERANK_MODELS = {
    key: model for key, model in _rerank_models().items()
    if key not in MODELS
    and not provider_model_retired(model.provider, model.id, model.upstream_id, at=CATALOG_RESOLVED_AT)
}
if _RERANK_MODELS:
    _rerank_endpoints = _apply_provider_manifest_expiry(_build_endpoints(_RERANK_MODELS))
    apply_gateway_admission_holds(_RERANK_MODELS, _rerank_endpoints)
    MODELS.update(_RERANK_MODELS)
    MODEL_ENDPOINTS.update(_rerank_endpoints)
