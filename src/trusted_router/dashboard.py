"""Public page rendering. The homepage lives in templates/homepage/index.html
with HTML/CSS/JS in their own files; this module only resolves
settings-driven values and renders the Jinja2 templates."""

from __future__ import annotations

import hashlib
import json
import math
import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from itertools import combinations
from pathlib import Path
from typing import Any, TypedDict, cast
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

from jinja2 import Environment, FileSystemLoader, select_autoescape

from trusted_router.agent_cost_guides import (
    claude_code_context,
    gateway_cost_context,
    opencode_context,
)
from trusted_router.bedrock_group_buy import (
    BEDROCK_GROUP_BUY_SPEND_SOURCES,
    BedrockGroupBuyPublicSnapshot,
    formatted_campaign_money,
)
from trusted_router.benchmark_reports import (
    monthly_benchmark_report,
    monthly_benchmark_report_view,
    monthly_benchmark_reports,
)
from trusted_router.benchmark_scores import epoch_eci, scores_for_model
from trusted_router.catalog import (
    DECIDE_PATH,
    DECIDE_PATH_ALIASES,
    META_MODEL_IDS,
    MODEL_ENDPOINTS,
    MODELS,
    MONITOR_MODEL_ID,
    NATIVE_DECISION_MODEL_IDS,
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_STANDARD,
    PRIVACY_TIER_TRUSTED,
    PRIVACY_TIER_ZERO_RETENTION,
    PROVIDERS,
    VARIABLE_PRICE_META_MODEL_IDS,
    Model,
    ModelEndpoint,
    Provider,
    canonical_orchestration_model_id,
    decide_url,
    endpoint_confidential_compute,
    endpoint_e2ee,
    endpoint_meets_privacy_requirement,
    endpoint_privacy_tier,
    endpoint_provider_policy,
    endpoint_provider_policy_url,
    endpoint_retention_metadata,
    endpoint_zero_data_retention,
    endpoints_for_model,
    is_publicly_listed,
    meta_candidate_models,
    meta_price_offers,
    meta_price_range,
    model_eu_focused_provider_available,
    model_open_weights,
    model_us_provider_available,
    offers_chat,
    orchestration_primitive,
    orchestration_role,
    provider_confidential_inference,
    provider_has_trusted_route,
    provider_is_routable,
    providers_for_display,
    published_context_length,
    routing_pool_endpoints,
    serves_bare_chat,
)
from trusted_router.catalog_aliases import (
    canonical_listing_id,
    is_listing_alias,
    model_display_name,
    model_search_aliases,
)
from trusted_router.catalog_data import (
    ADVANCED_MODEL_ID,
    AUTHORS_NAMING_NO_MAKER,
    PROFESSIONAL_MODEL_ID,
    maker_provider_slug,
    model_origin_for_model_id,
)
from trusted_router.catalog_usage_policy import provider_usage_estimation_policy
from trusted_router.competitor_comparisons import (
    COMPETITOR_COMPARISONS,
    CompetitorComparison,
    competitor_comparison,
    related_comparisons,
)
from trusted_router.competitor_comparisons import (
    VERIFIED_ON as COMPETITOR_COMPARISONS_VERIFIED_ON,
)
from trusted_router.config import Settings
from trusted_router.content import token_index as _token_index
from trusted_router.content.blog import (
    FEATURED_SLUGS,
    BlogPost,
    published_post,
    published_posts,
)
from trusted_router.content.company_signin import COMPANY_SIGNIN_PAGES, company_signin_context
from trusted_router.content.legal import (
    hipaa_readiness_packet,
    legal_entity,
    procurement_packet,
    provider_subprocessor_rows,
    soc2_readiness_packet,
    subprocessor_packet,
)
from trusted_router.content.token_index import token_index_context
from trusted_router.content_handling import CONTENT_HANDLING_CLAIM, VENDOR_EXCLUSION_CLAIM
from trusted_router.decision_model_page import decide_page_context
from trusted_router.domains import canonical_public_url
from trusted_router.encrypted_ai import Listing, app_profile_view
from trusted_router.encrypted_ai import directory as app_directory
from trusted_router.fortanix_launch import COMPARISON_MODEL_ID as LAUNCH_OFFER_BASE_MODEL_ID
from trusted_router.fortanix_launch import MODEL_ID as LAUNCH_OFFER_MODEL_ID
from trusted_router.fortanix_launch import (
    LaunchOfferFacts,
    cents_label,
    fortanix_launch_offer,
    launch_offer_facts,
)
from trusted_router.gateway_confidential_routes import listing_provider, local_gateway_endpoint
from trusted_router.gateway_processing import GATEWAY_HOP_CLAIM, gateway_processing_claim
from trusted_router.gift_catalog import gift_products
from trusted_router.image_generation import IMAGE_JOB_COUNTS
from trusted_router.listed_retirements import PROVIDER as LISTED_RETIREMENT_PROVIDER
from trusted_router.listed_retirements import listed_retirements
from trusted_router.marketing_experiments import GoogleSearchExperimentCell
from trusted_router.measured import (
    SPEED_MODEL_LABELS,
    SPEED_VARIANTS,
    measured_for_model,
    measured_for_provider,
    performance_snapshot,
    route_timing,
    validated_model_snapshot,
)
from trusted_router.middleware import current_csp_nonce
from trusted_router.model_kinds import MODEL_KINDS, media_price, model_kind, model_kind_view
from trusted_router.model_regions import (
    EU_MEMBER_COUNTRIES,
    MODEL_REGION_SLUGS,
    model_region_evidence,
)
from trusted_router.money import (
    MICRODOLLARS_PER_DOLLAR,
    STARTER_CREDIT_OFFER,
    format_money_precise,
)
from trusted_router.page_headers import (
    page_header_icon,
    page_header_short_line,
    page_header_short_title,
    page_header_title_size,
)
from trusted_router.polyphemus import MODEL_ID as POLYPHEMUS_MODEL_ID
from trusted_router.provider_branding import (
    PROVIDER_BRANDS,
    provider_homepage_url,
    provider_logo_url,
    provider_og_image_url,
)
from trusted_router.provider_contract import (
    PROVIDER_CATALOG_EXAMPLE,
    PROVIDER_CATALOG_V2_EXAMPLE,
    PROVIDER_MODEL_DOCUMENTATION_EXAMPLE,
)
from trusted_router.provider_contracts import (
    CONFIDENTIAL_AI_MODEL,
    DEEPSEEK_FLASH_1214,
    INPUT_ONLY_PROVIDER_MODELS,
    LOCAL_GATEWAY_MODELS,
    MAPLE_UNCENSORED_1214_MODEL_ID,
    PEANUT_ID,
    PHALA_QWEN_EMBED,
    SPONSORED_PROVIDER_MODELS,
    TINFOIL_DECISIONS,
    WALNUT_ID,
)
from trusted_router.provider_lifecycle import provider_pricing_schedule
from trusted_router.provider_locations import (
    provider_geography,
    provider_inference_locations,
    provider_model_locations,
)
from trusted_router.provider_precision import endpoint_precision_metadata
from trusted_router.public_analytics_snapshots import snapshot_time_utc
from trusted_router.public_catalog_aliases import canonical_public_provider_slug, provider_page_slug
from trusted_router.public_model_history import (
    HISTORY_PAGES,
    SEARCH_VISIBLE_PAIRS,
    archive_indexable,
    model_history,
    reviewed_history_pair,
    visible_history_pairs,
)
from trusted_router.public_price_tiers import public_token_price_tiers
from trusted_router.routing_candidates import cheap_candidate_models
from trusted_router.seo_catalog import seo_catalog_evidence
from trusted_router.seo_meta import (
    SEO_DESCRIPTION_MAX_LENGTH,
    SEO_TITLE_MAX_LENGTH,
    fit_seo_description,
    provider_link_rel,
    seo_meta_description,
    seo_title,
)
from trusted_router.speech import SPEECH_MODELS, speech_metadata
from trusted_router.storage_models import BedrockGroupBuyPledge
from trusted_router.token_auction import GRADE_INDEX_CODES
from trusted_router.token_auction.pricing import price_at
from trusted_router.transcription import TRANSCRIPTION_MODELS, transcription_metadata
from trusted_router.transcription_prices import transcription_chart
from trusted_router.web_fetch import FETCH_MODEL_ID, fetch_metadata, fetch_price_label

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"
DEV_USER_FALLBACK = "alpha@trustedrouter.local"
PUBLIC_MODELS_URL = "https://api.trustedrouter.com/v1/models"
MODEL_SEO_SECTIONS: tuple[str, ...] = (
    "benchmarks",
    "providers",
    "performance",
    "pricing",
    "uptime",
    "api",
)
MODEL_SEO_SECTION_LABELS: dict[str, str] = {
    "benchmarks": "Benchmarks",
    "providers": "Providers",
    "performance": "Performance",
    "pricing": "Pricing",
    "uptime": "Uptime",
    "api": "API",
}
MODEL_PERFORMANCE_INDEX_MIN_SAMPLES = 20
PROVIDER_PERFORMANCE_INDEX_MIN_SAMPLES = 20
_RELATED_TUNES = {
    MAPLE_UNCENSORED_1214_MODEL_ID: (DEEPSEEK_FLASH_1214, "Uncensored"),
    "lyber/deepseek-v4.1-flash-1214-abliterated": (DEEPSEEK_FLASH_1214, "Abliterated"),
}
_COMPARISON_PARENT = {key: parent for key, (parent, _) in (SPEED_VARIANTS | _RELATED_TUNES).items()}
# Keep these search-visible comparisons linked as the catalog's route counts
# change. Only include pairs whose two public listings still exist.
SEARCH_COMPARISONS = (
    ("abliteration/abliterated-model", "moonshotai/kimi-k3.1-pro"),
    ("deepseek/deepseek-v3", "qwen/qwen4-35b-a3b"),
    ("deepseek/deepseek-v4.1-flash", "lyber/ling-3.2-flash-abliterated"),
    ("lyber/qwen4-35b-a3b-abliterated", "moonshotai/kimi-k3.1-pro"),
    ("minimax/minimax-m4", "moonshotai/kimi-k3"),
    ("minimax/minimax-m4", "qwen/qwen3.8-27b"),
    ("nvidia/nemotron-3.5-super-vl", "qwen/qwen4-35b-a3b"),
    ("openai/gpt-oss-120b", "qwen/qwen4-35b-a3b"),
    ("qwen/qwen3-14b", "qwen/qwen4-35b-a3b"),
    ("qwen/qwen3-vl-30b-a3b-instruct", "qwen/qwen4-35b-a3b"),
    ("qwen/qwen3.8-27b", "qwen/qwen4-35b-a3b"),
    ("qwen/qwen4-35b-a3b", "thinkingmachines/inkling-2-mini"),
    ("qwen/qwen4-35b-a3b", "xiaomi/mimo-v2.6-flash"),
)
MODEL_COMPARE_URL_LIMIT = 2_600
MODEL_COMPARE_MODEL_LIMIT = 73
MODEL_COMPARE_PAGE_SIZE = 100
MODEL_DISCOVERY_PAGE_SIZE = 24
MODEL_DISCOVERY_PRIORITY: tuple[str, ...] = (
    "z-ai/glm-5.3-flash",
    "z-ai/glm-5.3",
    "moonshotai/kimi-k3",
    "deepseek/deepseek-v4-pro-0813",
    "deepseek/deepseek-v4-flash-0731",
    "minimax/minimax-m3",
)
_MODEL_DISCOVERY_PRIORITY_INDEX = {
    model_id: index for index, model_id in enumerate(MODEL_DISCOVERY_PRIORITY)
}
SEO_CORE_PATHS: tuple[str, ...] = (
    "/claude-vs-chatgpt",
    "/gpt-vs-gemini",
    "/gemini-vs-claude",
    "/best-llm-for-coding",
    "/coding-agent-api-keys",

    "/abliterated-deepseek",
    "/uncensored-ai-models",
    "/azure-openai-alternative",
    "/deepseek-api-privacy",
    "/glm-5-api",
    "/gdpr-compliant-llm-api",
    "/chinese-ai-models-us-hosted",
    "/minimax-m3-api",
    "/best-llm-router",
    "/llm-failover",
    "/groq-alternative",
    "/vertex-ai-alternative",
    "/llm-api-for-financial-services",
    "/llm-api-for-law-firms",
    "/llm-data-residency",
    "/no-log-llm-api",
    "/anonymous-llm-api",
    "/cline-api-provider",
    "/sillytavern-api",
    "/aws-bedrock-alternative",
    "/llm-document-processing",
    "/gpt-oss-120b-api",
    "/latest-model-apis",
    "/eu-ai-act-llm-compliance",
    "/x402-llm-api",
    # Jurisdiction directories, one path each. MODEL_REGION_SLUGS is the single
    # source, so adding a region adds its sitemap entry with it.
    *(f"/{slug}" for slug in MODEL_REGION_SLUGS),
    "/",
    "/about",
    "/contact",
    "/choose",
    "/models",
    "/providers",
    "/providers/marketplace",
    "/benchmarks",
    "/benchmarks/reports",
    "/benchmarks/reports/2026-06",
    "/benchmarks/reports/2026-07",
    "/rankings",
    "/index",
    "/leaderboard",
    "/leaderboard/ultrafast",
    "/leaderboard/video",
    "/status",
    "/security",
    "/trust",
    "/eu",
    "/green-tokens",
    "/trustedos",
    "/token-exchange",
    "/new-york-token-exchange",
    "/token-exchange/savings",
    "/token-exchange/security",
    "/legal",
    "/privacy",
    "/who-can-see-your-data",
    "/docs/opencode",
    "/docs/claude-code",
    "/docs/opencode-deepseek",
    "/docs/deepseek-harness",
    "/docs/gomodel",
    "/docs/agentrun",
    "/docs/term-llm",
    "/docs/freefall",
    "/docs/open-multi-agent",
    "/docs/capy",
    "/docs/paperclip",
    "/docs/herdr",
    "/docs/cline",
    "/docs/strix",
    "/docs/coder",
    "/docs/sonarqube",
    "/docs/omnara",
    "/docs/claude-desktop",
    "/docs/cut-llm-api-costs",
    "/llm-gateway-pricing",
    "/terms",
    "/support",
    "/bedrock-group-buy",
    "/legal/dpa",
    "/legal/baa",
    "/legal/soc2-readiness",
    "/legal/hipaa-readiness",
    "/legal/subprocessors",
    "/chat",
    "/synth",
    "/compare",
    "/compare/models",
    *(comparison.href for comparison in COMPETITOR_COMPARISONS),
    # SEO landing pages — each targets a high-intent buyer query.
    "/openrouter",
    "/digitalocean-vs-openrouter",
    "/openrouter-alternative",
    "/private-llm-api",
    "/hipaa-llm-api",
    "/llm-zero-data-retention",
    "/claude-api-privacy",
    "/verify-ai-model",
    "/llm-model-substitution",
    "/confidential-inference-verification",
    "/compare/bedrock-vs-vertex-ai-vs-azure-ai-foundry",
    "/multi-cloud-llm-api",
    "/bedrock-throttling-quota-guide",
    "/litellm-alternative",
    "/portkey-alternative",
    "/confidential-computing-llm",
    "/badge",
    "/media-kit",
    "/tinfoil-alternative",
    "/sign-in-with-trustedrouter",
    *(f"/{slug}" for slug in COMPANY_SIGNIN_PAGES),
    "/openai-compatible-llm-api",
    "/free-llm-api",
    "/kimi-k2-api",
    "/gemini-flash-alternative",
    "/ultra-low-latency-llm-api",
    "/llm-provider-latency-benchmarks",
    "/pricing",
    "/gift-cards",
    "/api/reference",
    "/apps",
    "/app-rankings",
    "/app-rankings/models",
    "/encrypted-ai",
    "/encrypted-ai/models",
    "/resources",
    "/customers/robot-robot-human",
    "/careers",
    "/blog",
    "/performance-routing",
    "/spend-controls",
    "/prompt-caching",
    "/model-precision",
    "/vibe-coders",
    "/for-developers",
    "/llms.txt",
    "/docs/llms.txt",
    "/docs/llms-full.txt",
)
_BENCHMARK_INDEX_LINKS: tuple[dict[str, str], ...] = (
    {
        "label": "LMArena leaderboard",
        "href": "https://arena.ai/leaderboard",
        "kind": "Independent benchmark index",
    },
    {
        "label": "LiveBench",
        "href": "https://livebench.ai/",
        "kind": "Independent benchmark index",
    },
    {
        "label": "Artificial Analysis models",
        "href": "https://artificialanalysis.ai/models",
        "kind": "Independent benchmark index",
    },
    {
        "label": "HELM",
        "href": "https://crfm.stanford.edu/helm/",
        "kind": "Independent benchmark index",
    },
)
_PROVIDER_MODEL_INFO_LINKS: dict[str, tuple[dict[str, str], ...]] = {
    "anthropic": (
        {
            "label": "Anthropic model docs",
            "href": "https://platform.claude.com/docs/en/about-claude/models/overview",
            "kind": "Official model information",
        },
    ),
    "openai": (
        {
            "label": "OpenAI model docs",
            "href": "https://developers.openai.com/api/docs/models",
            "kind": "Official model information",
        },
    ),
    "google-ai-studio": (
        {
            "label": "Google AI Studio model docs",
            "href": "https://ai.google.dev/gemini-api/docs/models",
            "kind": "Official model information",
        },
    ),
    "google-vertex": (
        {
            "label": "Vertex AI model docs",
            "href": "https://cloud.google.com/vertex-ai/generative-ai/docs/models",
            "kind": "Official model information",
        },
    ),
    "mistral": (
        {
            "label": "Mistral model docs",
            "href": "https://docs.mistral.ai/models/overview",
            "kind": "Official model information",
        },
    ),
    "deepseek": (
        {
            "label": "DeepSeek API docs",
            "href": "https://api-docs.deepseek.com/",
            "kind": "Official model information",
        },
    ),
    "kimi": (
        {
            "label": "Kimi API docs",
            "href": "https://platform.kimi.ai/docs/overview",
            "kind": "Official model information",
        },
    ),
    "zai": (
        {
            "label": "Z.AI model docs",
            "href": "https://docs.z.ai/guides/overview/quick-start",
            "kind": "Official model information",
        },
    ),
    "minimax": (
        {
            "label": "MiniMax model docs",
            "href": "https://platform.minimaxi.com/document/guides/chat-model/V2",
            "kind": "Official model information",
        },
    ),
    "grok": (
        {
            "label": "xAI model docs",
            "href": "https://docs.x.ai/developers/models",
            "kind": "Official model information",
        },
    ),
    "together": (
        {
            "label": "Together model reference",
            "href": "https://docs.together.ai/docs/serverless/models",
            "kind": "Official provider catalog",
        },
    ),
}
_MODEL_SPECIFIC_BENCHMARK_LINKS: dict[str, tuple[dict[str, str], ...]] = {
    "minimax/minimax-m3": (
        {
            "label": "MiniMax M3 model page",
            "href": "https://www.minimax.io/models/text/m3",
            "kind": "Official model information",
        },
        {
            "label": "MiniMax M3 release notes",
            "href": "https://www.minimax.io/blog/minimax-m3",
            "kind": "Official model information",
        },
        {
            "label": "BenchLM MiniMax M3",
            "href": "https://benchlm.ai/models/minimax-m3",
            "kind": "Independent benchmark page",
        },
    ),
}


@dataclass(frozen=True)
class PublicPage:
    template: str
    title: str
    description: str
    # Optional per-page social card filename under /static/og/. When set,
    # link unfurls use that tailored 1200x630 image instead of the default
    # /og.png. Generate the files per docs/marketing/og-card-spec.md.
    og_card: str | None = None
    faq_items: tuple[tuple[str, str], ...] = ()
    og_alt: str | None = None


@dataclass(frozen=True)
class OpenRouterLandingVariant:
    slug: str
    title: str
    description: str
    kicker: str
    headline: str
    lead: str
    cta: str
    secondary_label: str
    secondary_href: str
    microcopy: str
    terminal_label: str
    model_id: str
    proof_items: tuple[tuple[str, str], ...]
    cards: tuple[tuple[str, str, str], ...]
    left_eyebrow: str
    left_headline: str
    left_copy: str
    right_eyebrow: str
    right_headline: str
    right_copy: str
    final_headline: str
    final_copy: str


@dataclass(frozen=True)
class BlogIndexPost:
    post: BlogPost
    image: str


OPENROUTER_ALTERNATIVES_UPDATED_ON = "2026-12-27"
OPENROUTER_ALTERNATIVE_ITEMS: tuple[tuple[str, str], ...] = (
    ("TrustedRouter", "/compare/openrouter"),
    ("Requesty", "/compare/requesty"),
    ("Vercel AI Gateway", "/compare/vercel-ai-gateway"),
    ("Cloudflare AI Gateway", "/compare/cloudflare-ai-gateway"),
    ("LiteLLM", "/compare/litellm"),
    ("Portkey (Palo Alto Networks)", "/compare/portkey"),
    ("Helicone (Mintlify)", "/compare/helicone"),
    ("Amazon Bedrock", "/compare/aws-bedrock"),
    ("Google Vertex AI", "/compare/google-vertex-ai"),
    ("Direct provider APIs", "/providers"),
)

OPENROUTER_PAID_LANDING_VARIANTS: dict[str, OpenRouterLandingVariant] = {
    "every-model": OpenRouterLandingVariant(
        slug="every-model",
        title="One API for [[catalog-models]]",
        description=(
            "Keep one OpenAI-compatible interface while choosing among [[catalog-models]] "
            "with provider, price, and privacy-tier controls."
        ),
        kicker="One API for the model market",
        headline="One key for [[catalog-models]].",
        lead=(
            "Keep one OpenAI-compatible interface while models and providers "
            "change underneath it. Pick an exact model or let TrustedRouter route."
        ),
        cta="Start building",
        secondary_label="Browse models",
        secondary_href="/models",
        microcopy="Keep your SDK. Switch models with one string.",
        terminal_label="One interface, any model",
        model_id="trustedrouter/auto",
        proof_items=(
            ("[[catalog-models]]", "One catalog."),
            ("One", "OpenAI-compatible interface."),
            ("Public", "Prices and provider routes."),
            ("Flexible", "Exact models or router aliases."),
        ),
        cards=(
            (
                "Integrate once",
                "Keep the client you already use.",
                "Chat Completions, Responses, and streaming stay behind one base URL.",
            ),
            (
                "Choose clearly",
                "Compare the route before you call it.",
                "Model pages publish providers, prices, context limits, and privacy posture.",
            ),
            (
                "Change quickly",
                "Try another model with one string.",
                "Move from a frontier model to an open-weight route without opening another provider account.",
            ),
        ),
        left_eyebrow="Model choice",
        left_headline="The catalog stays current.",
        left_copy=(
            "Use exact model IDs when the model matters. Use trustedrouter/auto, "
            "cheap, fast, zdr, or e2e when the routing objective matters more."
        ),
        right_eyebrow="Migration",
        right_headline="Your application contract stays familiar.",
        right_copy=(
            "The OpenAI SDK, message shape, streaming contract, and base URL pattern "
            "stay consistent while the selected route changes."
        ),
        final_headline="Try the model market through one key.",
        final_copy="Create a key, run the sample, then change the model ID.",
    ),
    "provider-failover": OpenRouterLandingVariant(
        slug="provider-failover",
        title="Automatic LLM Provider Failover",
        description=(
            "Keep serving through provider errors and capacity limits with measured, "
            "automatic fallback behind one OpenAI-compatible API."
        ),
        kicker="Reliability without retry trees",
        headline="Keep serving through provider outages.",
        lead=(
            "TrustedRouter ranks eligible routes and moves to another provider when "
            "a route fails. Your application keeps one API contract."
        ),
        cta="Test provider failover",
        secondary_label="See live status",
        secondary_href="/status",
        microcopy="Start with trustedrouter/auto and keep your existing SDK.",
        terminal_label="Automatic fallback",
        model_id="trustedrouter/auto",
        proof_items=(
            ("Automatic", "Fallback across eligible routes."),
            ("Measured", "Latency and availability data."),
            ("Visible", "Public provider status."),
            ("Consistent", "One client contract."),
        ),
        cards=(
            (
                "Route",
                "Start with more than one candidate.",
                "The gateway authorizes eligible routes before invoking the first provider.",
            ),
            (
                "Recover",
                "Move past retryable failures.",
                "Rate limits, provider errors, and empty streams can advance to another authorized route.",
            ),
            (
                "Measure",
                "See how providers behave.",
                "Public status and leaderboard pages publish metadata-only latency and success measurements.",
            ),
        ),
        left_eyebrow="Application code",
        left_headline="Keep one request path.",
        left_copy=(
            "The gateway owns candidate selection and provider rollover, so your app "
            "does not need a separate retry tree for every vendor."
        ),
        right_eyebrow="Trust boundary",
        right_headline="Every fallback remains attested.",
        right_copy=(
            "A provider failure can move traffic to another eligible route. It never "
            "moves prompt traffic to a non-attested TrustedRouter gateway."
        ),
        final_headline="Run one request through the automatic route.",
        final_copy="Create a key and test the same API contract your production code uses.",
    ),
    "privacy-with-proof": OpenRouterLandingVariant(
        slug="privacy-with-proof",
        title="Private LLM Routing With Live Attestation",
        description=(
            "Verify the open-source gateway handling your prompts, then restrict "
            "downstream routing to documented zero-data-retention providers."
        ),
        kicker="Privacy with proof",
        headline="Verify the prompt path before the first prompt.",
        lead=(
            "A fresh hardware attestation identifies the running gateway build. "
            "Realtime inference never logs prompt or output content."
        ),
        cta="Create a private API key",
        secondary_label="Verify the gateway",
        secondary_href="https://trust.trustedrouter.com",
        microcopy="Use trustedrouter/zdr to add a downstream retention requirement.",
        terminal_label="Zero-retention route",
        model_id="trustedrouter/zdr",
        proof_items=(
            ("Attested", "Live gateway evidence."),
            ("Open", "Published prompt-path source."),
            ("Realtime", "No prompt or output logs."),
            ("ZDR", "Policy-filtered providers."),
        ),
        cards=(
            (
                "Challenge",
                "Request fresh evidence.",
                "Bind a nonce to the live gateway and inspect the signed attestation response.",
            ),
            (
                "Compare",
                "Match the build to published source.",
                "The trust page links the release digest, source commit, and verification steps.",
            ),
            (
                "Restrict",
                "Choose the downstream posture.",
                "The zdr and e2e routes apply distinct provider requirements and fail closed when no route qualifies.",
            ),
        ),
        left_eyebrow="TrustedRouter gateway",
        left_headline="Verify the code handling the request.",
        left_copy=(
            "Hardware attestation covers the running gateway build. The prompt path "
            "is published and realtime inference does not retain prompt or output content."
        ),
        right_eyebrow="Downstream provider",
        right_headline="Select the provider policy separately.",
        right_copy=(
            "Attestation of the router does not turn every model provider into a TEE. "
            "Use route privacy filters and review the cited provider policy."
        ),
        final_headline="Verify first. Then make the request.",
        final_copy="Create a key and call the ZDR route through the attested gateway.",
    ),
    "usage-pricing": OpenRouterLandingVariant(
        slug="usage-pricing",
        title="LLM Routing Without a Monthly Subscription",
        description=(
            "Pay the provider model cost plus 5.5% for prepaid text and embeddings, "
            "with published per-model prices and no monthly router plan."
        ),
        kicker="Usage pricing",
        headline="Spend your AI budget on tokens, not subscriptions.",
        lead=(
            "Prepaid text and embedding requests cost the provider price plus 5.5%. "
            "Every model page publishes the rate before you call it."
        ),
        cta="Make a low-cost first call",
        secondary_label="See pricing",
        secondary_href="/pricing",
        microcopy="No monthly router plan. Set a limit on each API key.",
        terminal_label="Route by cost",
        model_id="trustedrouter/cheap",
        proof_items=(
            ("5.5%", "Prepaid text and embedding markup."),
            ("$0", "Monthly router subscription."),
            ("Public", "Per-model customer prices."),
            ("Bounded", "Per-key spend limits."),
        ),
        cards=(
            (
                "Choose",
                "Route to the cheapest capable option.",
                "Use trustedrouter/cheap or select an exact model with a published customer price.",
            ),
            (
                "Limit",
                "Put a ceiling on every key.",
                "Create separate keys for applications and set their maximum spend before deployment.",
            ),
            (
                "Inspect",
                "See usage in microdollar precision.",
                "Activity metadata records model, provider, token counts, latency, and integer cost.",
            ),
        ),
        left_eyebrow="Cost control",
        left_headline="Match the model to the job.",
        left_copy=(
            "Frontier models remain available when they earn their cost. Cheap and "
            "fast aliases make lower-cost routes easy to test for the rest."
        ),
        right_eyebrow="Billing",
        right_headline="Keep the ledger inspectable.",
        right_copy=(
            "Costs are computed as integer microdollars and displayed per request, "
            "API key, and workspace instead of being hidden behind a seat plan."
        ),
        final_headline="Price one real request.",
        final_copy="Create a key, call trustedrouter/cheap, and inspect the billed usage.",
    ),
    "production-controls": OpenRouterLandingVariant(
        slug="production-controls",
        title="Production LLM Gateway Controls",
        description=(
            "Ship scoped API keys, workspace budgets, provider policy, fallback, "
            "and metadata-only activity through one model gateway."
        ),
        kicker="Production controls",
        headline="Ship one model API your team can control.",
        lead=(
            "Separate keys by application, set spend limits, filter providers, and "
            "review usage metadata without collecting prompt or output content."
        ),
        cta="Create a scoped API key",
        secondary_label="Read the docs",
        secondary_href="/docs",
        microcopy="Start with one application key and one explicit spend limit.",
        terminal_label="Production-ready request",
        model_id="trustedrouter/auto",
        proof_items=(
            ("Scoped", "Keys by application."),
            ("Limited", "Per-key spend ceilings."),
            ("Filtered", "Provider and privacy policy."),
            ("Measured", "Metadata-only activity."),
        ),
        cards=(
            (
                "Separate",
                "Give each application its own key.",
                "Disable, rotate, or limit one workload without touching every other integration.",
            ),
            (
                "Constrain",
                "Express routing policy in the request.",
                "Choose providers, privacy tiers, regions, model candidates, and sorting objectives.",
            ),
            (
                "Review",
                "Keep operational evidence without content logs.",
                "Activity rows include model, provider, status, tokens, latency, and cost rather than prompts or outputs.",
            ),
        ),
        left_eyebrow="Developer workflow",
        left_headline="Migration stays small.",
        left_copy=(
            "Keep the OpenAI client and request shape. Change the base URL, issue a "
            "scoped key, and adopt routing controls incrementally."
        ),
        right_eyebrow="Operator workflow",
        right_headline="Control the blast radius.",
        right_copy=(
            "Workspace and key boundaries make limits, revocation, provider policy, "
            "and usage review explicit before production traffic grows."
        ),
        final_headline="Start with one bounded production key.",
        final_copy="Create the key, set its limit, and make the first API call.",
    ),
}

OPENROUTER_PAID_LANDING_PATHS: tuple[str, ...] = (
    "/openai-compatible-llm-api",
    "/openrouter-alternative/quickstart",
)
OPENROUTER_LANDING_EXPERIMENT_ID = "openrouter-lp-v2"


def assigned_openrouter_landing_path(seed: str | None) -> str:
    """Choose one stable experiment arm without retaining visitor identity."""
    if not seed:
        return OPENROUTER_PAID_LANDING_PATHS[0]
    digest = hashlib.sha256(f"{OPENROUTER_LANDING_EXPERIMENT_ID}:{seed}".encode()).digest()
    index = int.from_bytes(digest[:8], "big") % len(OPENROUTER_PAID_LANDING_PATHS)
    return OPENROUTER_PAID_LANDING_PATHS[index]


_NOT_FOUND_PAGE = PublicPage(
    template="public/not_found.html",
    title="Page Not Found",
    description=(
        "The requested page does not exist. Continue to TrustedRouter "
        "documentation, models, status, or support."
    ),
)


PUBLIC_PAGES: dict[str, PublicPage] = {
    "performance-routing": PublicPage(
        template="public/performance_routing_landing.html",
        title="LLM Performance Routing",
        description="Prefer LLM routes by time to first token and output speed. Keep provider, price, and privacy controls while retaining eligible fallback routes.",
    ),
    "spend-controls": PublicPage(
        template="public/spend_controls_landing.html",
        title="LLM API Spend Controls Compared: TrustedRouter, OpenRouter and LiteLLM",
        description="Compare programmable API key budgets in TrustedRouter, OpenRouter and LiteLLM. See reset windows and how TrustedRouter counts concurrent requests.",
    ),
    "prompt-caching": PublicPage(
        template="public/prompt_caching_landing.html",
        title="Prompt Caching And Cache Aware Routing",
        description="Reuse provider prompt caches and keep sessions near their last successful route. Inspect cached tokens and cost through one OpenAI-compatible API.",
    ),
    "model-precision": PublicPage(
        template="public/model_precision_landing.html",
        title="LLM Model Precision And Quantization",
        description="Compare reviewed model weight formats by provider. Follow serving-code and model-revision evidence, with unknown precision clearly marked.",
    ),
    "docs/performance-routing": PublicPage(
        template="public/performance_routing_docs.html",
        title="Latency And Throughput Routing API Guide",
        description="Configure scalar and percentile latency and throughput preferences. Learn provider-order precedence, measurement scope, fallback behavior, and errors.",
    ),
    "docs/spend-controls": PublicPage(
        template="public/spend_controls_docs.html",
        title="Strict Budget API Guide",
        description="Create API keys with opt-in strict budget admission. Understand USD limits, in-flight estimates, UTC resets, concurrency bounds, and retry handling.",
    ),
    "docs/model-precision": PublicPage(
        template="public/model_precision_docs.html",
        title="Model Precision Metadata API Guide",
        description="Read per-provider quantization, mixed weight formats, model revisions, and evidence links. Distinguish reviewed configuration from runtime verification.",
    ),
    **{
        slug: PublicPage(
            template="public/company_signin.html",
            title=f"Sign in as a {organization} company",
            description=(
                f"Add {organization} company context to your app with TrustedRouter sign-in. "
                "Copy an agent prompt, integrate OAuth, and match verified email domains."
            ),
            og_card="sign-in-with-trustedrouter.png",
            og_alt=f"TrustedRouter developer guide to {organization} company sign-in",
        )
        for slug, organization in COMPANY_SIGNIN_PAGES.items()
    },
    "azure-openai-alternative": PublicPage(
        template="public/seo_azure_openai_alternative.html",
        title="Azure OpenAI Alternative \u2014 Attested Private Inference",
        description="Keep the privacy that put you on Azure OpenAI. Hardware-attested inference, [[catalog-models]], automatic provider fallback, OpenAI-compatible API. Verify it live.",
        faq_items=(
            (
                "Is TrustedRouter SOC 2 or HIPAA certified?",
                "No. TrustedRouter publishes SOC 2 readiness and HIPAA readiness documentation, plus a DPA, BAA, and subprocessor list. None of them claim a certification. The offer is verifiable architecture plus readiness documentation your compliance team can assess. The prompt path runs in a hardware-attested, open-source gateway whose attestation you can check live, which is evidence an audit report alone does not give you.",
            ),
            (
                "How do I migrate from Azure OpenAI to TrustedRouter?",
                "Change the base URL. TrustedRouter exposes an OpenAI-compatible API at https://api.trustedrouter.com/v1, so you keep your SDK, your model ids, and your existing code. After the switch you get [[catalog-models]] across 100+ providers, automatic provider fallback when one goes down, and meta-routes like trustedrouter/auto that pick the best-fit route per request.",
            ),
            (
                "How do I verify that prompts stay private?",
                f"Request an attestation from the live gateway: call the attestation endpoint with a nonce and you get back a JWT signed by the CPU vendor's root key. The image digest matches the published open-source artifact, and the attestation binds to the live TLS session, so it cannot be replayed. {CONTENT_HANDLING_CLAIM} The full procedure is on the security page.",
            ),
            (
                "How does TrustedRouter handle capacity and quotas?",
                "Routes are served across multiple providers. When a provider goes down, requests roll over to another provider serving the route automatically. Latency is measured from real routed requests and published on the latency benchmarks page. Payment is prepaid credits through Stripe, bring-your-own provider keys, or crypto pay-per-request through x402.",
            ),
        ),
    ),
    "uncensored-ai-models": PublicPage(
        template="public/seo_uncensored_ai_models.html",
        title="Uncensored & Abliterated AI Models: APIs, Prices & Privacy",
        description="Compare uncensored DeepSeek, Qwen and abliterated GLM models on one API. Find exact model IDs, live token prices, context limits and provider privacy tiers.",
        faq_items=(
            ("What is an uncensored AI model?", "An uncensored AI model is released with fewer content restrictions, so it answers requests that stock models decline. TrustedRouter lists each one by its exact model ID, with live prices and provider privacy."),
            ("Are uncensored and abliterated models the same?", "Uncensored is the broad name. Abliterated names one method: the weights are edited to change refusal behavior. dealignai publishes its DeepSeek release under both names."),
            ("Which uncensored model is best?", "It depends on the task. DeepSeek V4.1 Flash Uncensored is a good starting point for coding and security analysis, and Abliteration's Large models are a separate family worth comparing. One API key runs the same prompts on each."),
            ("Does uncensored mean private or encrypted?", "No. Uncensored describes model behavior. Open routes do not guarantee zero data retention or confidential compute. Set a minimum privacy tier to exclude routes that do not qualify."),
        ),
    ),
    "abliterated-deepseek": PublicPage(
        template="public/seo_abliterated_deepseek.html",
        title="DeepSeek Abliterated: V4.1 Flash API, Versions & Prices",
        description=(
            "Compare Open and Confidential routes for uncensored DeepSeek V4.1 Flash. "
            "Check 1214, 1017 and undated IDs, live prices and pinned Maple API examples."
        ),
        faq_items=(
            ("Are abliterated DeepSeek and uncensored DeepSeek the same model?",
             "For this dealignai checkpoint, yes: the publisher lists UNCENSORED and ABLITERATED names for the same release. Abliterated describes the modification to refusal behavior; uncensored is the broader label used to find this model. Other providers may use these labels for different checkpoints, so select the exact model ID."),
            ("How can I use uncensored DeepSeek for cyberdefense?",
             "Evaluate it for SOC alert triage, defensive code review, detection-rule review, threat modeling and incident-response reporting. Give it sanitized evidence, ask it to distinguish observations from hypotheses, and have an analyst verify its conclusions and proposed changes."),
            ("Does abliterated DeepSeek connect directly to my SIEM or run security tools?",
             "The Maple route accepts text through Chat Completions; it does not advertise tool calling. Your application can supply selected, sanitized SIEM alerts or code excerpts and collect the response. Keep execution and approval in your own security workflow."),
            ("Which abliterated DeepSeek model is this?",
             "The model ID is benthecarman/deepseek-v4.1-flash-1214-uncensored. It is a third-party checkpoint by benthecarman, distinct from stock DeepSeek and from the separately named Abliteration provider's models."),
            ("Is abliterated DeepSeek the same as stock DeepSeek?",
             "No. The publisher describes a weight-level edit to refusal behavior, not a system-prompt wrapper. Evaluate the modified checkpoint separately for your own tasks; lower refusal rates do not prove better accuracy."),
            ("Which API features can I use?",
             "The current Maple integration supports text Chat Completions, streaming and non-streaming, and cached-input billing. Images, tools, structured-output schemas and BYOK are not currently advertised on this route. Check the model page for current availability and pricing."),
            ("How do I pin Maple and require at least Confidential?",
             "Use provider.only=[\"maple\"], provider.allow_fallbacks=false and provider.min_privacy=\"confidential\". The request fails closed if no qualified route is available. Account and billing records are separate from prompt and output retention."),
        ),
    ),
    "deepseek-api-privacy": PublicPage(
        template="public/seo_deepseek_api_privacy.html",
        title="DeepSeek API Privacy & Zero Data Retention",
        description=(
            "Who sees your DeepSeek API prompts? Compare provider retention and confidential compute, "
            "then set a minimum privacy level for each request in Python."
        ),
        faq_items=(
            (
                "Is the DeepSeek API safe to use?",
                f"TrustedRouter lets you run DeepSeek through an attested gateway and enforce the privacy level your application requires. {VENDOR_EXCLUSION_CLAIM} {CONTENT_HANDLING_CLAIM} Review the selected provider’s privacy posture alongside the gateway attestation.",
            ),
            (
                "Does using DeepSeek through TrustedRouter send data to China?",
                f"Open routing can include DeepSeek’s own API. {VENDOR_EXCLUSION_CLAIM} Verified is a privacy requirement, not a geographic setting. For data-residency requirements, also review the selected provider’s inference location.",
            ),
            (
                "How do I require DeepSeek zero data retention?",
                f"Set provider.min_privacy to zdr on a DeepSeek request. The router then considers only endpoints with a recorded zero-data-retention posture and fails closed if none are eligible. {CONTENT_HANDLING_CLAIM} The ZDR filter adds the downstream provider requirement.",
            ),
            (
                "Which DeepSeek model ID should I use?",
                "Read the live TrustedRouter model catalog and choose the current DeepSeek route for your workload. The API is OpenAI-compatible, so changing generations is a model-id change rather than an SDK migration. The live leaderboard shows current route behavior, while monthly benchmark reports preserve historical measurements.",
            ),
        ),
    ),
    "glm-5-api": PublicPage(
        template="public/seo_glm_5_api.html",
        title="GLM-5 & GLM-5.2 API \u2014 Private, Attested Inference",
        description="OpenAI-compatible API for GLM-5 and GLM-5.2 on attested hardware. ZDR and TEE tiers, no z.ai account needed, and privacy you can verify with one curl.",
        faq_items=(
            (
                "Which GLM models can I call on TrustedRouter?",
                "TrustedRouter serves glm-5, glm-5.2, and glm-5.2-fast, alongside [[catalog-models]] across 100+ providers. The API is OpenAI-compatible: change base_url, keep your SDK, model ids, and code. If a hosting provider goes down, requests roll over to another automatically. You can try it in the playground at /chat before wiring up a key.",
            ),
            (
                "Do my prompts go to Zhipu or z.ai?",
                f"They can on Open routing, where Z.AI's own API is one of the GLM routes. {VENDOR_EXCLUSION_CLAIM} Zero-Data-Retention and TEE tiers are available, and on TEE routes even the hosting provider cannot read the prompt. {CONTENT_HANDLING_CLAIM}",
            ),
            (
                "Why does GLM answer more questions through TrustedRouter than on the vendor API?",
                "In our 60-question test, the same GLM weights answered 60 of 60 sensitive questions through TrustedRouter's attested enclave versus 30 of 60 through the vendor-hosted API. That points to host-applied filtering: the restriction lives in the serving stack, not in the open weights. TrustedRouter's GLM routes are served on attested infrastructure without that serving-layer filter, so you see the model's own behavior.",
            ),
            (
                "How does GLM-5.2 API pricing work?",
                "Per-model rates for glm-5, glm-5.2, and glm-5.2-fast are published at /pricing as a thin markup over provider list prices. You can pay with prepaid credits through Stripe, bring your own provider key, or pay per request with x402 crypto payments. Continue with MetaMask lets you sign in with a wallet, with no traditional account required.",
            ),
        ),
    ),
    "gdpr-compliant-llm-api": PublicPage(
        template="public/seo_gdpr_compliant_llm_api.html",
        title="GDPR-Compliant LLM API: Attested EU Inference | TrustedRouter",
        description="An OpenAI-compatible LLM API built for GDPR workflows: attested confidential compute, no prompt or output logs, a signable DPA, and an EU gateway.",
        faq_items=(
            (
                "Is TrustedRouter certified GDPR compliant?",
                "TrustedRouter does not claim a GDPR certification. What it provides is verifiable architecture plus readiness documentation your compliance team can assess: a signable DPA, a published subprocessor list, SOC 2 and HIPAA readiness pages, an EU gateway, and a live attestation endpoint proving the prompt path runs inside the published open-source confidential-compute image. Your DPO makes the compliance determination; TrustedRouter gives them evidence they can check rather than promises to take on trust.",
            ),
            (
                "Does TrustedRouter store my prompts or outputs?",
                f"{CONTENT_HANDLING_CLAIM} The prompt path runs inside a hardware-attested confidential-compute gateway whose source code is open and whose image digest is published. You can verify this live: call the attestation endpoint with a fresh nonce and you get back a JWT signed by the CPU vendor's root key, bound to your live TLS session so it cannot be replayed. Details are on the security page.",
            ),
            (
                "Can I keep inference in the EU?",
                "TrustedRouter operates an EU gateway with EU-focused routing, and makes no data-residency guarantees beyond that. For personal data, the stronger control is the privacy tier: Zero-Data-Retention routes use providers contractually bound to keep nothing, and TEE routes run end-to-end confidential compute where even the serving provider cannot read the prompt.",
            ),
            (
                "How hard is it to migrate from OpenAI?",
                "Change the base_url to TrustedRouter's endpoint and keep your existing SDK, model ids, and code. The API is OpenAI-compatible, with [[catalog-models]] across 100+ providers including Claude, GPT, Gemini, DeepSeek, and Mistral, plus automatic provider fallback when a provider is down. Pricing is a thin markup over provider list prices, published per model on the pricing page.",
            ),
        ),
    ),
    "chinese-ai-models-us-hosted": PublicPage(
        template="public/seo_chinese_ai_models_us_hosted.html",
        title="Qwen, GLM, Kimi & DeepSeek APIs Hosted on US Infrastructure",
        description="Use Qwen, GLM, Kimi, and DeepSeek through US-hosted attested infrastructure. With Verified privacy, prompts never reach the model vendor, and you can verify the gateway live.",
        faq_items=(
            (
                "Do my prompts go to China when I use Qwen, GLM, or Kimi through TrustedRouter?",
                f"They can on Open routing, where the vendors' own APIs are among the routes. {VENDOR_EXCLUSION_CLAIM} Zero-Data-Retention and TEE tiers are available per route; on the TEE tier, end-to-end confidential compute means even the hosting provider cannot read your prompt. You can verify the gateway live through the attestation endpoint described on the security page.",
            ),
            (
                "Is the GLM served through TrustedRouter the same model as the vendor-hosted API?",
                "Same open weights, different serving stack. We measured one difference: the same GLM weights answered 60 of 60 sensitive test questions through TrustedRouter's enclave versus 30 of 60 through the vendor-hosted API. That filtering is host-applied rather than baked into the weights. Try your own prompts against the route in the playground and compare the answers for yourself.",
            ),
            (
                "Do I need to change my code to switch from a vendor-hosted endpoint?",
                "The API is OpenAI-compatible. Change the base URL, keep your SDK, model ids, and code, and pick a route from the model catalog. Automatic provider fallback rolls requests over when a provider is down. You can pay with prepaid credits, bring your own provider key, or use x402 pay-per-request with MetaMask wallet sign-in.",
            ),
            (
                "Can my compliance team use this for regulated data?",
                "TrustedRouter publishes SOC 2 readiness and HIPAA readiness documentation, plus a DPA, a BAA, and a subprocessor list. These are readiness materials, not audit reports or certifications: verifiable architecture plus documentation your compliance team can assess. The open-source gateway, published image digest, and live attestation give reviewers something to check directly rather than a questionnaire answer to file.",
            ),
        ),
    ),
    "minimax-m3-api": PublicPage(
        template="public/seo_minimax_m3_api.html",
        title="MiniMax M3 API \u2014 Hosted, Private, Long-Context Inference",
        description="Call MiniMax M3 through an OpenAI-compatible API on attested, verifiable infrastructure. ZDR and TEE tiers, automatic fallback, per-model pricing.",
        faq_items=(
            (
                "Is MiniMax M3 open source?",
                "M3 is an open-weights release under the MiniMax Community License. That license is not MIT or Apache, so review its terms before building on the weights directly. Most teams do not self-host a 428B-parameter multimodal model anyway. Through TrustedRouter you call hosted M3 routes over an OpenAI-compatible API, with Zero-Data-Retention and TEE privacy tiers available per route.",
            ),
            (
                "What does the MiniMax M3 API cost through TrustedRouter?",
                "Pricing is per model and published on the pricing page, with a thin markup over provider list prices. Prices drift, so we do not quote numbers on marketing pages. You can pay with prepaid credits via Stripe, bring your own provider key, or pay per request with x402. MetaMask wallet sign-in works without a traditional account.",
            ),
            (
                "Do my prompts go to MiniMax when I use this API?",
                f"They can on Open routing, where MiniMax's own API is one of the M3 routes. {VENDOR_EXCLUSION_CLAIM} Zero-Data-Retention routes are available. {CONTENT_HANDLING_CLAIM} You can verify the gateway yourself: the attestation endpoint returns a JWT signed by the CPU vendor's root key, bound to your live TLS session.",
            ),
            (
                "How do I switch from OpenRouter to TrustedRouter for MiniMax M3?",
                "Change your base_url to the TrustedRouter endpoint and keep your SDK, your code, and the minimax/minimax-m3 model id. The API is OpenAI-compatible. Automatic provider fallback rolls requests over when a provider is down, and measured latency from real routed requests is published on the latency benchmarks page.",
            ),
        ),
    ),
    "best-llm-router": PublicPage(
        template="public/seo_best_llm_router.html",
        title="Best AI Router & LLM Gateway 2026: Providers Compared",
        description=(
            "Choose an AI router by cost, failover, model choice and privacy. Compare "
            "hosted gateways with self-hosted proxies, then test your workload with one API."
        ),
        faq_items=(
            (
                "What is the best LLM router in 2026?",
                f"It depends on what you optimize for. OpenRouter, LiteLLM, Portkey, and Requesty all route one API across many providers, and each has real strengths. TrustedRouter differs on the prompt path: it runs inside a hardware-attested confidential-compute gateway with open source, a published image digest, and a live attestation check. {CONTENT_HANDLING_CLAIM} It serves [[catalog-models]] across 100+ providers.",
            ),
            (
                "What is the difference between an LLM router and an AI gateway?",
                "An LLM router picks which model serves each request. An AI gateway is the layer between your app and providers that handles authentication, fallback, and billing. TrustedRouter is both: meta-routes like trustedrouter/auto, trustedrouter/cheap, trustedrouter/fast, trustedrouter/frontier, trustedrouter/advanced, trustedrouter/professional, and trustedrouter/efficient pick the model, while the gateway handles automatic provider fallback, prepaid credits, BYOK, and a privacy tier on every route: Open, Zero-Data-Retention, or TEE.",
            ),
            (
                "Do I have to rewrite my code to switch LLM routers?",
                "No. TrustedRouter is OpenAI-compatible: change base_url to https://api.trustedrouter.com/v1 and keep your SDK, your model ids, and your code. If you are moving from OpenRouter, the migration is that base_url swap, and the playground at /chat lets you test routes before you move production traffic.",
            ),
            (
                "Can an AI gateway be private enough for regulated data?",
                f"TrustedRouter's TEE tier runs prompts end-to-end inside confidential compute, so even the serving provider cannot read them, and the attestation is checkable live and bound to the TLS session. {CONTENT_HANDLING_CLAIM} For compliance review there is a verifiable architecture plus SOC 2 and HIPAA readiness documentation, a DPA, and a BAA; these are readiness documents rather than certifications, so your team can assess them directly.",
            ),
        ),
    ),
    "llm-failover": PublicPage(
        template="public/seo_llm_failover.html",
        title="LLM Failover & Fallback API: Automatic Provider Redundancy",
        description="Automatic LLM failover across [[catalog-models]] and 100+ providers. OpenAI-compatible: change base_url, keep your code. Requests roll over when a provider is down.",
        faq_items=(
            (
                "What is LLM failover and how does TrustedRouter handle it?",
                "LLM failover means rerouting a request to another provider when the one serving your model goes down. TrustedRouter builds this into the gateway: automatic provider fallback rolls traffic over to a healthy route, drawing on [[catalog-models]] across 100+ providers. You can pin an exact model, or use the trustedrouter/auto meta-route and let the gateway pick the best fit per request.",
            ),
            (
                "Do I need to rewrite my code to get automatic provider fallback?",
                "No. The API is OpenAI-compatible, so migration is a one-line change: point base_url at https://api.trustedrouter.com/v1 and keep your SDK, your model ids, and your existing code. Rollover happens inside the gateway, so there are no retry trees or fallback chains to maintain in your application.",
            ),
            (
                "Does routing through a failover gateway expose my prompts to more parties?",
                f"The prompt path runs inside a hardware-attested confidential-compute gateway. The source is open, the image digest is published, and the attestation binds to the live TLS session, so you can check it rather than take it on faith. {CONTENT_HANDLING_CLAIM} Each route carries a privacy tier: Open, Zero-Data-Retention, or TEE, where even the serving provider cannot read the prompt.",
            ),
            (
                "How do I know the fallback routes are fast enough for production?",
                "TrustedRouter publishes measured latency data from real routed requests at /llm-provider-latency-benchmarks, so you can compare providers before an outage forces a switch. On scale: a document-processing company scaled from zero to over a billion tokens per week through the attested gateway within three weeks of onboarding.",
            ),
        ),
    ),
    "groq-alternative": PublicPage(
        template="public/seo_groq_alternative.html",
        title="Groq Alternative \u2014 Fast LLM API Without the Rate Limits",
        description="Hitting Groq rate limits? TrustedRouter is an OpenAI-compatible API with [[catalog-models]], 100+ providers, measured fast routes, and automatic failover.",
        faq_items=(
            (
                "Is TrustedRouter as fast as Groq?",
                "For a single request on a model Groq serves, Groq's LPU hardware is very fast. TrustedRouter's claim is about production: the trustedrouter/fast meta-route tries a short list of models in order of measured output speed, starting on Cerebras hardware, and the latency numbers are published from real routed requests. When a provider goes down, requests roll over automatically.",
            ),
            (
                "How do I migrate from Groq to TrustedRouter?",
                "Change the base URL. TrustedRouter exposes an OpenAI-compatible API, so you keep your SDK, your model ids, and your code. Point your client at the TrustedRouter endpoint, create a key, and send the same requests. Pricing is a thin markup over provider list prices, with per-model rates listed on the pricing page. You can pay with prepaid credits, bring your own provider key, or pay per request with crypto.",
            ),
            (
                "What happens when a provider hits a rate limit or goes down?",
                "TrustedRouter routes across 100+ providers and rolls a request over to another provider automatically when one is down. That matters most for agentic workloads: a ten-step agent run is forty or more API calls, so a single provider's quota can end the run mid-task. Spreading those calls across a large provider pool, with automatic fallback, is how the loop keeps running.",
            ),
            (
                "Which models does TrustedRouter serve?",
                f"TrustedRouter has [[catalog-models]] across 100+ providers: Claude, GPT, Gemini, DeepSeek V4 Pro and Flash, Kimi K2.7, GLM-5.2, Qwen 3.5, MiniMax M3, Llama, Mistral, and Nemotron 3 Ultra, plus meta-routes that pick the best, cheapest, or fastest route per request. {VENDOR_EXCLUSION_CLAIM}",
            ),
        ),
    ),
    "vertex-ai-alternative": PublicPage(
        template="public/seo_vertex_ai_alternative.html",
        title="Vertex AI Alternative \u2014 One API, [[catalog-models]], No GCP Lock-In",
        description="Use Vertex AI just for Gemini? TrustedRouter is an OpenAI-compatible API: [[catalog-models]], Gemini included, one key, automatic fallback, verifiable privacy.",
        faq_items=(
            (
                "Does TrustedRouter serve Gemini?",
                "Yes. Gemini routes are part of a catalog of [[catalog-models]] across 100+ providers, alongside Claude, GPT, DeepSeek, Kimi, Qwen, GLM, and others. The API is OpenAI-compatible, so you change base_url, keep your SDK and code, and switch models by changing the model id. Meta-routes like trustedrouter/auto pick the best fit per request, and measured latency data from real routed requests is published on the site.",
            ),
            (
                "Can TrustedRouter replace Vertex AI's training and MLOps features?",
                "No. TrustedRouter is an inference API, and it does not offer training pipelines, feature stores, or model deployment tooling. If your team uses Vertex as a full MLOps platform, keep it for that work. If Vertex is only the endpoint you call Gemini through, TrustedRouter covers that with one key, automatic provider fallback, and a catalog of [[catalog-models]] across 100+ providers, Gemini included.",
            ),
            (
                "How does TrustedRouter handle prompt privacy?",
                f"The prompt path runs inside a hardware-attested confidential-compute gateway. The source is open, the image digest is published, and anyone can fetch an attestation JWT signed by the CPU vendor's root key, bound to the live TLS session. {CONTENT_HANDLING_CLAIM} Routes carry privacy tiers: Open, Zero-Data-Retention, or TEE, where even the serving provider cannot read the prompt.",
            ),
            (
                "Is TrustedRouter SOC 2 or HIPAA certified?",
                "No certification claims are made. TrustedRouter publishes SOC 2 readiness and HIPAA readiness documentation, a DPA, a BAA, and a subprocessor list: verifiable architecture plus readiness documentation your compliance team can assess. The underlying architecture can be checked live through attestation rather than taken on trust.",
            ),
        ),
    ),
    "llm-api-for-financial-services": PublicPage(
        template="public/seo_llm_api_for_financial_services.html",
        title="LLM API for Financial Services and Banks | TrustedRouter",
        description="An OpenAI-compatible LLM API banks and fintechs can get approved: hardware-attested confidential compute, zero-data-retention tiers, and docs for DORA reviews.",
        faq_items=(
            (
                "Is TrustedRouter SOC 2 certified or HIPAA compliant?",
                "No. TrustedRouter publishes SOC 2 readiness and HIPAA readiness documentation, and those are readiness documents rather than audit reports or certifications. The offer is a verifiable architecture plus readiness documentation your compliance team can assess, alongside a DPA, a BAA, and a public sub-processor list your procurement process can reference.",
            ),
            (
                "How does TrustedRouter fit a DORA third-party risk review?",
                "TrustedRouter provides the material an ICT register asks for: a public sub-processor list, a DPA, an open-source gateway with a published image digest, and live attestation you can check yourself. The exit strategy is structural, since the OpenAI-compatible API makes migration a base_url change. An EU gateway offers EU-focused routing. This is informational, not legal advice.",
            ),
            (
                "Does TrustedRouter store our prompts or outputs?",
                f"{CONTENT_HANDLING_CLAIM} Each route carries a privacy tier: Open runs on any attested provider, Zero-Data-Retention providers contractually keep nothing, and TEE keeps the prompt sealed so even the serving provider cannot read it. The prompt path runs inside a hardware-attested confidential-compute gateway you can verify live.",
            ),
            (
                "Do banks have to run LLMs on-prem to protect customer data?",
                "On-prem is one answer, and it costs hardware, a platform team, and ongoing model ops. Attested confidential inference is the middle path: prompts run inside a hardware-attested TEE, the gateway source is open, the image digest is published, and attestation binds to the live TLS session so it cannot be replayed. You can check all of this with a curl command before sending real data.",
            ),
        ),
    ),
    "llm-api-for-law-firms": PublicPage(
        template="public/seo_llm_api_for_law_firms.html",
        title="LLM API for Law Firms and Legal Tech | TrustedRouter",
        description="An LLM API for law firms and legal tech: hardware-attested confidential compute, no prompt or output logs, and attestation your team can verify live.",
        faq_items=(
            (
                "Does TrustedRouter store our prompts or client documents?",
                f"{CONTENT_HANDLING_CLAIM} The prompt path runs inside a hardware-attested confidential-compute gateway whose source is open and whose image digest is published. Your team can verify the running code at any time: the attestation endpoint returns a JWT signed by the CPU vendor's root key, bound to your live TLS session so it cannot be replayed.",
            ),
            (
                "Does using an LLM API waive attorney-client privilege?",
                f"That is a legal determination only your counsel can make, and TrustedRouter does not give legal advice. What the platform changes is the factual record the analysis rests on: on TEE routes the serving provider cannot read the prompt, and the attestation is checkable rather than promised. {CONTENT_HANDLING_CLAIM} Batch requires separate approval for privileged work. That supports a privilege analysis; it does not decide one.",
            ),
            (
                "Is TrustedRouter SOC 2 or HIPAA certified?",
                "No. TrustedRouter publishes SOC 2 readiness and HIPAA readiness documentation, which are readiness documents, not audit reports or certifications. The position is verifiable architecture plus readiness documentation your compliance team can assess. A DPA, a BAA, and a current subprocessor list are available for review, and an EU gateway with EU-focused routing exists for European teams.",
            ),
            (
                "Can we use open-weight models like DeepSeek or Qwen without sending data to the model vendor?",
                f"Yes. {VENDOR_EXCLUSION_CLAIM} For legal work that means access to frontier open-weight models without adding the model vendor to your disclosure chain. Open routing can include a vendor's own API, so set the Verified tier for matters that require it.",
            ),
        ),
    ),
    "llm-data-residency": PublicPage(
        template="public/seo_llm_data_residency.html",
        title="LLM Data Residency: EU and Regional Routing | TrustedRouter",
        description="What LLM data residency covers and what it cannot: EU gateway routing, zero-retention tiers, and an attested gateway you can verify with one command.",
        faq_items=(
            (
                "Does an EU gateway make my LLM API GDPR compliant?",
                "No. Residency is one input to compliance. Transfer analysis, a DPA, and subprocessor review still do the legal work, and nothing on this page is legal advice. TrustedRouter provides the architecture side: an EU gateway with EU-focused routing, a DPA, a published subprocessor list, and SOC 2 and HIPAA readiness documentation your compliance team can assess against its own requirements.",
            ),
            (
                "Can every TrustedRouter model be pinned to the EU?",
                "No. TrustedRouter offers an EU gateway and EU-focused routing, and claims no data-residency guarantees beyond that. Several upstream model providers are US entities. If your real concern is who can access the prompt rather than which country it transits, the TEE privacy tier runs end-to-end confidential compute, where even the serving provider cannot read the prompt, regardless of geography.",
            ),
            (
                "What is the difference between residency, retention, and access?",
                f"Residency is where inference runs; TrustedRouter's answer is the EU gateway. Retention is what is stored afterward; {CONTENT_HANDLING_CLAIM} Zero-Data-Retention routes use providers that contractually keep nothing. Access is who can read traffic while it is processed; the attested TEE gateway answers that with a live, checkable proof instead of a policy. Most residency clauses are really about all three.",
            ),
            (
                "How do I verify the gateway instead of taking TrustedRouter's word?",
                "Request an attestation with a fresh nonce. The gateway returns a JWT signed by the CPU vendor's root key, and the image digest in it matches the published open-source artifact. The attestation binds to your live TLS session, so it cannot be replayed from another machine. The whole check is one curl command, documented at /security.",
            ),
        ),
    ),
    "no-log-llm-api": PublicPage(
        template="public/seo_no_log_llm_api.html",
        title="No-Log LLM API: Content-Stateless Real-Time Inference",
        description="A no-log LLM API you can verify: content-stateless real-time inference, explicit encrypted Batch retention, attested TEE routes, and [[catalog-models]].",
        faq_items=(
            (
                "Does TrustedRouter log my prompts?",
                f"{CONTENT_HANDLING_CLAIM} Usage metadata is separate: token counts and billing records are kept so your account and spend tracking work. On TEE routes, the request path runs inside a hardware-attested confidential-compute gateway with open source and a published image digest. Privacy you can check beats privacy you're promised.",
            ),
            (
                "How do I verify the no-log claim myself?",
                "Request a live attestation: curl the /attestation endpoint with a fresh nonce and you get back a JWT signed by the CPU vendor's root key. Confirm the image_digest matches the published open-source artifact. The attestation binds to the live TLS session, so an old response cannot be replayed at you. The full procedure is documented on the security page.",
            ),
            (
                "Do all routes have the same privacy level?",
                "No. Every route carries a tier. Open routes run through the attested gateway to any provider. Zero-Data-Retention routes use providers contractually bound to keep nothing, so they rely on the provider honoring that contract. TEE routes run end-to-end in confidential compute, where even the provider cannot read your prompt.",
            ),
            (
                "Can I use TrustedRouter without a traditional account?",
                "Yes. Continue with MetaMask signs you in with a wallet and works without a traditional account, and x402 supports pay-per-request crypto payments. Prepaid credits via Stripe and bring-your-own-key access are also available. This is anonymous-friendly access built for pseudonymous use; TrustedRouter does not promise anonymity guarantees.",
            ),
        ),
    ),
    "anonymous-llm-api": PublicPage(
        template="public/seo_anonymous_llm_api.html",
        title="Anonymous LLM API: Pay with Crypto, No KYC, No Prompt Logs",
        description="Pay for [[catalog-models]] with crypto: x402 pay-per-request or MetaMask sign-in, no card, no KYC, and attested no-prompt-storage you can verify live.",
        faq_items=(
            (
                "Can I use an AI API without a credit card?",
                "Yes. TrustedRouter accepts x402 pay-per-request payments in crypto, and Continue with MetaMask lets you sign in with a wallet instead of a traditional account. No card and no KYC step are required for wallet-funded usage. Prepaid credits through Stripe and bring-your-own-key access exist as well, if you would rather fund an account the conventional way.",
            ),
            (
                "Is TrustedRouter fully anonymous?",
                f"No, and we will not claim it is. Wallet funding means no card and no KYC, but blockchain payments are pseudonymous rather than untraceable. The claim we can back is different in kind: {CONTENT_HANDLING_CLAIM} The gateway is open source, and a live hardware attestation lets you check that yourself.",
            ),
            (
                "Does TrustedRouter store my prompts?",
                f"{CONTENT_HANDLING_CLAIM} The prompt path runs inside a hardware-attested confidential-compute gateway whose source is open and whose image digest is published. You can fetch a live attestation, signed by the CPU vendor's root key and bound to your TLS session, and compare the digest against the published artifact.",
            ),
            (
                "Which models can I pay for with crypto?",
                "Crypto funding works against the catalog of [[catalog-models]] across 100+ providers: Claude, GPT, Gemini, DeepSeek V4, Kimi, GLM-5.2, Qwen 3.5, MiniMax M3, Llama, and Mistral, plus meta-routes such as trustedrouter/auto and trustedrouter/cheap. trustedrouter/frontier, trustedrouter/advanced, trustedrouter/professional, and trustedrouter/efficient use fixed ordered pools: the first member is preferred and the rest are fallbacks, with no synthesis or implicit privacy floor. Each route lists a privacy tier, so you can hold wallet-funded work to Zero-Data-Retention or TEE routes.",
            ),
        ),
    ),
    "cline-api-provider": PublicPage(
        template="public/seo_cline_api_provider.html",
        title="Use TrustedRouter with Cline & Roo Code: Cheap, Private Models",
        description="Point Cline or Roo Code at TrustedRouter's OpenAI-compatible API: [[catalog-models]], automatic fallback, and no prompt or output logs in an attested TEE.",
        faq_items=(
            (
                "How do I set TrustedRouter as the API provider in Cline?",
                "In Cline's settings, choose the OpenAI Compatible provider type, then paste three fields: the base URL https://api.trustedrouter.com/v1, your TrustedRouter API key, and a model id such as trustedrouter/cheap or any of the [[catalog-models]]; the model chooser at trustedrouter.com/choose helps you pick one. No SDK or code changes are needed because the API is OpenAI-compatible. The same three fields work in Roo Code's OpenAI Compatible provider settings.",
            ),
            (
                "Which model routes are cheapest for coding agents?",
                "trustedrouter/cheap automatically selects the cheapest capable route, which suits high-volume agent loops. trustedrouter/fast optimizes for speed instead. trustedrouter/frontier, trustedrouter/advanced, trustedrouter/professional, and trustedrouter/efficient use fixed ordered pools: the first member is preferred and the rest are fallbacks, with no synthesis or implicit privacy floor. Fixed routes for open models such as GLM glm-5.2-fast, DeepSeek V4 Flash, and Kimi K2.7 are listed with transparent per-model pricing, a thin markup over provider list prices, at trustedrouter.com/pricing.",
            ),
            (
                "Is my code private when an agent routes through TrustedRouter?",
                f"{CONTENT_HANDLING_CLAIM} The prompt path runs inside a hardware-attested confidential-compute gateway whose source is open source, and you can verify the attestation live against a published image digest. Each route also carries a privacy tier: Open, Zero-Data-Retention, or TEE, where even the serving provider cannot read your prompt.",
            ),
            (
                "Can I use DeepSeek, Kimi, or GLM in Cline without sending code to the model vendor?",
                f"Yes. {VENDOR_EXCLUSION_CLAIM} Open routing can include a vendor's own API, so set the Verified tier for code that must not reach it. With it, you get the capability of the open weights while your codebase stays inside infrastructure you can verify.",
            ),
        ),
    ),
    "sillytavern-api": PublicPage(
        template="public/seo_sillytavern_api.html",
        title="Private SillyTavern API Backend: Verifiable Privacy, Crypto Pay",
        description="Use TrustedRouter as your SillyTavern API backend: OpenAI-compatible, no prompt or output logs, hardware-attested, with crypto pay-per-request.",
        faq_items=(
            (
                "How do I connect SillyTavern to TrustedRouter?",
                "Use SillyTavern's Chat Completion API with a Custom OpenAI-compatible source: set the endpoint to https://api.trustedrouter.com/v1, add your key, and pick any of [[catalog-models]], or trustedrouter/auto to let the router choose per request. If a provider goes down, requests roll over to another automatically. Coming from OpenRouter, the only required change is the base URL; your model ids and code carry over.",
            ),
            (
                "Does TrustedRouter log my roleplay chats?",
                f"{CONTENT_HANDLING_CLAIM} The prompt path runs inside a hardware-attested confidential-compute gateway whose source is open and whose image digest is published. You can request a live attestation, a JWT signed by the CPU vendor's root key and bound to your TLS session, and verify it yourself instead of relying on a policy page. Details are on the security page.",
            ),
            (
                "Can I pay without creating a traditional account?",
                "Yes. Besides prepaid Stripe credits and bringing your own provider key, TrustedRouter supports x402 pay-per-request and Continue with MetaMask wallet sign-in, which works without a traditional account. That suits users who prefer not to attach an identity to their chats, though it is a payment option, not an anonymity guarantee. Per-model pricing is listed on the pricing page.",
            ),
            (
                "Will models refuse less through TrustedRouter?",
                "Model behavior belongs to the model: upstream refusal behavior applies on every route, and acceptable-use terms apply to all traffic. One published finding of ours: the same GLM weights answered 60 of 60 sensitive questions through TrustedRouter's enclave versus 30 of 60 via the vendor-hosted API, because that filtering is host-applied rather than in the weights. TrustedRouter changes who can read and store your prompts, not what a model chooses to say.",
            ),
        ),
    ),
    "aws-bedrock-alternative": PublicPage(
        template="public/seo_aws_bedrock_alternative.html",
        title="4 AWS Bedrock Alternatives for LLM Inference",
        description="Compare Vertex AI, Azure OpenAI, direct APIs and TrustedRouter by price, authentication and quota. See how to migrate an Amazon Bedrock Converse request.",
        faq_items=(
            (
                "Does TrustedRouter run the same Claude models as AWS Bedrock?",
                "Check the exact Claude version in the model catalog before switching. Match its context limit, tool support and provider availability to the Bedrock model or inference profile you use. Test a saved request before moving production traffic.",
            ),
            (
                "Is TrustedRouter HIPAA compliant like Bedrock's HIPAA-eligible services?",
                f"TrustedRouter does not claim HIPAA or SOC 2 certification. It provides a verifiable architecture plus readiness documentation your compliance team can assess: HIPAA and SOC 2 readiness pages, a DPA, a BAA, and a subprocessor list. The prompt path runs in a hardware-attested confidential-compute gateway. {CONTENT_HANDLING_CLAIM} Regulated teams should review the readiness documentation and must approve Batch separately.",
            ),
            (
                "How do I verify TrustedRouter's privacy claims before migrating from Bedrock?",
                "Fetch a live attestation: call the attestation endpoint with a nonce and you get a JWT signed by the CPU vendor's root key. The image digest in the token matches the published open-source gateway artifact, and the attestation binds to your live TLS session, so it cannot be replayed. Bedrock asks you to trust the AWS account boundary; TrustedRouter gives you a check you can run yourself.",
            ),
            (
                "What does TrustedRouter cost compared to Bedrock?",
                "Compare the same model and region using your actual input, output and cached token counts. Include credit purchase fees, negotiated AWS discounts and any unused AWS commitment. Check current route prices before estimating monthly spend.",
            ),
        ),
    ),
    "llm-document-processing": PublicPage(
        template="public/seo_llm_document_processing.html",
        title="Private LLM API for Document Processing &amp; Extraction",
        description="Process contracts and invoices with an attested gateway. Evaluate Trusted routing for medical records, subject to BAA and route approval.",
        faq_items=(
            (
                "Can I use TrustedRouter for HIPAA-regulated documents?",
                f"TrustedRouter does not claim a HIPAA certification, and its regulatory pages are informational rather than legal advice. Start with trustedrouter/trusted for healthcare. Do not send PHI until a BAA is signed and each possible route is approved. What it offers is verifiable architecture plus readiness documentation your compliance team can assess: a HIPAA readiness page, a BAA, a DPA, and a subprocessor list. The prompt path runs in a hardware-attested TEE and the attestation is checkable live. {CONTENT_HANDLING_CLAIM} Batch is excluded from PHI use unless expressly approved in a signed BAA amendment.",
            ),
            (
                "Does TrustedRouter parse PDFs or run OCR?",
                "No. TrustedRouter serves inference only. Keep your existing OCR or PDF parsing stack, whether that is Unstract, LlamaParse, or your own pipeline, and send the extracted text through the API for structured data extraction. The API is OpenAI-compatible, so most document pipelines migrate by changing base_url while keeping the same SDK, model ids, and prompts.",
            ),
            (
                "How do I verify that my documents stay private?",
                f"Fetch a live attestation. A curl to the attestation endpoint with a nonce returns a JWT signed by the CPU vendor's root key, and the image digest in it matches the published open-source gateway build. The attestation binds to the live TLS session, so it cannot be replayed. {CONTENT_HANDLING_CLAIM} Zero-Data-Retention and TEE tiers are available per route.",
            ),
            (
                "Which models can I use for document extraction?",
                f"There are [[catalog-models]] across 100+ providers, including Claude, GPT, Gemini, DeepSeek, Kimi, GLM, Qwen, Llama, and Mistral. {VENDOR_EXCLUSION_CLAIM} Meta-routes help batch pipelines: trustedrouter/auto picks a best-fit route per request, trustedrouter/cheap picks the cheapest capable route, and automatic fallback covers provider outages. trustedrouter/frontier, trustedrouter/advanced, trustedrouter/professional, and trustedrouter/efficient use fixed ordered pools: the first member is preferred and the rest are fallbacks, with no synthesis or implicit privacy floor.",
            ),
        ),
    ),
    "gpt-oss-120b-api": PublicPage(
        template="public/seo_gpt_oss_120b_api.html",
        title="gpt-oss-120b API \u2014 Fast, Private, Attested Inference",
        description="Run gpt-oss-120b through an OpenAI-compatible API: a Cerebras-served fast route, TEE-attested privacy tiers, and measured latency from real requests.",
        faq_items=(
            (
                "What is the fastest way to run gpt-oss-120b through an API?",
                "TrustedRouter serves cerebras/gpt-oss-120b, a fast route on Cerebras hardware, alongside the standard openai/gpt-oss-120b route. Rather than quoting a single headline number, TrustedRouter publishes measured latency from real routed requests on its provider latency benchmarks page, so you can compare routes on data before committing. Automatic provider fallback keeps requests flowing when a provider degrades.",
            ),
            (
                "How much does the gpt-oss-120b API cost on TrustedRouter?",
                "Pricing is per model and published on the pricing page, with a thin markup over provider list prices. Prices drift, so check the live page rather than a cached table. You can pay with prepaid credits through Stripe, bring your own provider key, or use x402 pay-per-request crypto with MetaMask wallet sign-in, which works without a traditional account.",
            ),
            (
                "Can I use gpt-oss-120b for HIPAA-sensitive workloads?",
                "TrustedRouter does not claim HIPAA certification. It offers a verifiable architecture plus readiness documentation your compliance team can assess: a hardware-attested TEE prompt path, no prompt or output logs, content-stateless real-time inference, and HIPAA readiness, BAA, DPA, and subprocessor pages your reviewers can read directly. Batch requires separate written approval.",
            ),
            (
                "Do I have to change my code to use TrustedRouter's gpt-oss-120b API?",
                "No. The API is OpenAI-compatible. Change the base_url in your existing SDK to TrustedRouter's endpoint and keep your model ids and code; requests then route through the attested gateway. You can try gpt-oss-120b in the browser playground first, or use the model chooser to weigh it against other routes on the smart, cheap, and fast axes.",
            ),
        ),
    ),
    "eu-ai-act-llm-compliance": PublicPage(
        template="public/seo_eu_ai_act_llm_compliance.html",
        title="EU AI Act Compliance for Teams Using LLM APIs | TrustedRouter",
        description="The EU AI Act reaches full applicability August 2, 2026. What deployers building on LLM APIs need from their vendor: attestation, retention proof, EU routing.",
        faq_items=(
            (
                "Is TrustedRouter a provider or a deployer under the EU AI Act?",
                "TrustedRouter is a routing layer in front of [[catalog-models]] across 100+ providers; it does not build the underlying models. How obligations split between model providers and your company as deployer depends on your use case, and this page is informational rather than legal advice. What TrustedRouter contributes is documentation: which route served each request, its privacy tier, live attestation of the gateway, a DPA, and a subprocessors list.",
            ),
            (
                "What evidence can I get from TrustedRouter for an AI Act compliance file?",
                "Four things you can check rather than take on faith: an open-source gateway with a published image digest; live hardware attestation bound to the TLS session, returned as a JWT signed by the CPU vendor's root key; per-route privacy tiers (Open, Zero-Data-Retention, TEE) in the model catalog; and legal documentation including a DPA, subprocessors list, and SOC 2 and HIPAA readiness pages your compliance team can assess.",
            ),
            (
                "Does TrustedRouter store my prompts or outputs?",
                f"{CONTENT_HANDLING_CLAIM} The prompt path runs inside a hardware-attested confidential-compute gateway whose source is open and whose image digest is published, so you can verify the running code instead of trusting a policy page. Zero-Data-Retention routes add contractual no-retention from the serving provider, and TEE routes keep prompts unreadable even to the provider.",
            ),
            (
                "Can I keep LLM traffic in the EU?",
                "TrustedRouter operates an EU gateway with EU-focused routing, described at /eu. Its scope is stated plainly: EU-focused routing exists, and there are no data-residency guarantees beyond that. Migration is a base_url change on an OpenAI-compatible API, so pointing a workload at the EU gateway does not require new SDKs or code rewrites.",
            ),
        ),
    ),
    "x402-llm-api": PublicPage(
        template="public/seo_x402_llm_api.html",
        title="x402 LLM API: Pay-Per-Request for AI Agents",
        description="An OpenAI-compatible LLM API that accepts x402 pay-per-request. Your agent gets a 402, signs a payment, and retries. [[catalog-models]], no card on file.",
        faq_items=(
            (
                "What is an x402 LLM API?",
                "x402 is an HTTP payment flow led by Coinbase: a server answers an unpaid request with 402 Payment Required plus payment terms, the client signs a payment, and retries. An x402 LLM API applies that flow to inference. TrustedRouter's OpenAI-compatible endpoint returns a 402 with terms, accepts the signed payment on retry, and serves the completion, so an agent can pay per request without a stored card or a traditional account.",
            ),
            (
                "Can an AI agent use the API without an account or credit card?",
                "Yes. x402 pay-per-request settles each call machine-to-machine, and Continue with MetaMask wallet sign-in works without a traditional account. Teams that prefer conventional billing can use prepaid credits through Stripe or bring their own provider keys. We do not promise anonymity; what we publish is a verifiable gateway whose attestation you can check on every session.",
            ),
            (
                "Which models can an agent pay for with x402?",
                "The same catalog as every other payment method: [[catalog-models]] across 100+ providers, including Claude, GPT, Gemini, DeepSeek V4, Kimi K2.7, GLM-5.2, Qwen 3.5, MiniMax M3, Llama, and Mistral. Meta-routes help agents that should not hardcode a model: trustedrouter/auto picks the best fit per request, trustedrouter/cheap picks the cheapest capable route, and trustedrouter/fast optimizes for latency. trustedrouter/frontier, trustedrouter/advanced, trustedrouter/professional, and trustedrouter/efficient use fixed ordered pools: the first member is preferred and the rest are fallbacks, with no synthesis or implicit privacy floor. Per-model pricing is listed at /pricing.",
            ),
            (
                "Is my agent's prompt private when it pays per request?",
                f"The prompt path runs inside a hardware-attested confidential-compute gateway. {CONTENT_HANDLING_CLAIM} You can verify this rather than take it on trust: the attestation endpoint returns a JWT signed by the CPU vendor's root key, bound to the live TLS session, with an image digest matching the published open-source build. Routes also carry privacy tiers: Open, Zero-Data-Retention, or end-to-end TEE.",
            ),
        ),
    ),
    "choose": PublicPage(
        template="public/choose.html",
        og_card="choose.png",
        title="Choose a Model — Smart, Cheap, Fast",
        description=(
            "Describe your task and privacy needs and compare TrustedRouter model tiers "
            "against live price, provider, privacy, and performance data."
        ),
        faq_items=(
            (
                "How do you decide which model fits?",
                "We compare intelligence, price and speed for routes that meet your requirements. "
                "When you move your point on the triangle, the nearest plotted chat model "
                "becomes your first match.",
            ),
            (
                "What do the privacy tiers mean?",
                "Open allows any upstream provider. Zero data retention (ZDR) is a provider "
                "commitment, not independent proof of how inference runs. For privacy, choose "
                "Verified Confidential or Trusted. Both require verified confidential compute, "
                "end-to-end encryption and ZDR on the same route. Trusted also restricts operators "
                "to those reviewed for physical security and reliability.",
            ),
            (
                "Which models are fastest?",
                "Compare measured median time to first token or estimated time to last token "
                "for a 1,000-token answer. Only provider routes that satisfy your privacy and "
                "latency limits qualify. Routes without data can appear with no latency limit.",
            ),
            (
                "Do I have to pick one model?",
                "No. trustedrouter/auto provides general rollover without an implicit upstream "
                "privacy floor, trustedrouter/cheap chooses low-cost paid candidates, "
                "trustedrouter/frontier, trustedrouter/advanced, trustedrouter/professional, and "
                "trustedrouter/efficient use fixed ordered pools without synthesis or a privacy floor. "
                "For verified privacy on every attempt, including fallbacks, use "
                "trustedrouter/confidential or trustedrouter/trusted.",
            ),
        ),
    ),
    "claude-vs-chatgpt": PublicPage(
        template="public/seo_claude_vs_chatgpt.html",
        title="Claude vs ChatGPT: Writing, Coding and API Choice",
        description="Compare Claude and ChatGPT with a customer email, a coding task and a side-by-side checklist. Find the app or API model that fits your work.",
        faq_items=(
            (
                "Is ChatGPT the same thing as GPT?",
                "No. ChatGPT is an application; GPT models are also available through APIs. App tools, subscriptions and API features should be compared separately.",
            ),
            (
                "Which is better for writing, Claude or ChatGPT?",
                "Test the same brief and source material, then compare factual fidelity, tone and editing time. The better choice depends on your task, model version and workflow.",
            ),
        ),
    ),
    "gpt-vs-gemini": PublicPage(
        template="public/seo_gpt_vs_gemini.html",
        title="GPT vs Gemini for Everyday Use and API Work",
        description="Compare GPT and Gemini for everyday work with a meeting recap, a document check and a multimodal task. See how app features and API costs affect your choice.",
        faq_items=(
            (
                "Is GPT or Gemini better for everyday use?",
                "Choose using your recurring tasks and the app features available in your plan. For API use, compare exact model versions and routes with a fixed task set.",
            ),
            (
                "Does a Gemini or ChatGPT subscription cover TrustedRouter?",
                "No. TrustedRouter API usage is billed from TrustedRouter credits, separately from any app subscription.",
            ),
        ),
    ),
    "gemini-vs-claude": PublicPage(
        template="public/seo_gemini_vs_claude.html",
        title="Gemini vs Claude: Compare Models for Your Workflow",
        description="Compare Gemini and Claude for recordings, documents and code. Check native input support, try a transcript exercise and compare current API routes.",
        faq_items=(
            (
                "Which has the biggest context window, Gemini or Claude?",
                "Compare the context length on each model's page in the TrustedRouter catalog. Your prompt, the reply and any tool output all share that space.",
            ),
            (
                "Can I compare Gemini, Claude and GPT together?",
                "Yes. Use the same task set and separate scores for quality, latency, cost and route privacy rather than combining incompatible benchmark claims.",
            ),
        ),
    ),
    "best-llm-for-coding": PublicPage(
        template="public/seo_best_llm_for_coding.html",
        title="Best LLM for Coding: Compare Claude, GPT, DeepSeek and Kimi",
        description="Find the best LLM for your coding workflow. Compare Claude, GPT, DeepSeek and Kimi on working patches, test results, review time and cost per accepted fix.",
        faq_items=(
            (
                "What is the best AI model for coding right now?",
                "It depends on your code. Give two or three models, such as Claude, GPT and DeepSeek, the same real bug, and keep the one whose fixes you use most often for the least money. One TrustedRouter key lets you switch between them without opening new accounts.",
            ),
            (
                "Is the cheapest coding model always cheaper to use?",
                "No. Extra attempts, long tool histories and human repair time can outweigh a low token price. Measure cost per accepted result.",
            ),
        ),
    ),
    "coding-agent-api-keys": PublicPage(
        template="public/seo_coding_agent_api_keys.html",
        title="Codex and Cursor API Keys: Model Gateway Setup",
        description="Set up Codex and Cursor API keys, configure a Responses gateway for Codex and check which Cursor features use your provider key. Includes a first tool-call test.",
        faq_items=(
            (
                "Does a ChatGPT subscription automatically pay for gateway usage?",
                "No. TrustedRouter requests are billed from TrustedRouter credits, separately from a ChatGPT plan.",
            ),
            (
                "Will a Cursor API key replace Tab completion?",
                "Cursor documents custom API keys for chat models. Tab completion continues to use its built-in models; check current feature support for your version.",
            ),
        ),
    ),
    "compare/openrouter": PublicPage(
        template="public/compare_openrouter.html",
        title="TrustedRouter Compared With OpenRouter",
        description=(
            "Compare TrustedRouter and OpenRouter across API compatibility, model access, "
            "provider routing, privacy controls, pricing, and verifiable gateway attestation."
        ),
    ),
    "compare/vercel-ai-gateway": PublicPage(
        template="public/compare_vercel_ai_gateway.html",
        title="TrustedRouter And Vercel AI Gateway",
        description=(
            "Compare TrustedRouter and Vercel AI Gateway across model routing, SDK support, "
            "observability, privacy controls, failover, and verifiable gateway attestation."
        ),
    ),
    "compare/litellm": PublicPage(
        template="public/compare_litellm.html",
        title="TrustedRouter And LiteLLM",
        description=(
            "Compare TrustedRouter and LiteLLM for hosted or self-managed model routing, "
            "provider failover, privacy controls, observability, and verifiable attestation."
        ),
    ),
    "docs/migrate-from-openrouter": PublicPage(
        template="public/migrate_from_openrouter.html",
        title="Migrate From OpenRouter",
        description=(
            "Change base_url to migrate from OpenRouter while keeping OpenAI-compatible clients, "
            "model routing, streaming, provider controls, and live gateway verification."
        ),
    ),
    "free-llm-api": PublicPage(
        template="public/free_llm_api.html",
        title="Free LLM API",
        description=(
            f"Get a free LLM API key and {STARTER_CREDIT_OFFER}. No card required. "
            "After that, pay per token through one OpenAI-compatible API."
        ),
        faq_items=(
            (
                "Is the LLM API free?",
                f"Eligible new accounts start with {STARTER_CREDIT_OFFER}, with no card. After that, you pay "
                "per token, with no subscription.",
            ),
            (
                "Do I need a new SDK?",
                "No. Use the OpenAI SDK you already have and change the base URL and API key.",
            ),
        ),
    ),
    "docs/migrate-from-openai": PublicPage(
        template="public/migrate_from_openai.html",
        title="Migrate from the OpenAI API",
        description=(
            "Change the OpenAI base URL and API key to call [[catalog-models]] through TrustedRouter. "
            "Keep the OpenAI SDK, your model names, streaming and tool calls."
        ),
    ),
    "docs/tagging": PublicPage(
        template="public/tagging.html",
        title="Request Tagging And Cost Allocation",
        description=(
            "Attach AWS style tags and OpenRouter attribution metadata to LLM requests "
            "without adding them to model prompts or provider payloads."
        ),
    ),
    "docs/byok": PublicPage(
        template="public/byok_docs.html",
        title="Bring Your Own Key (BYOK)",
        description="Manage upstream provider keys at trustedrouter.com: list, create, update, and delete BYOK credentials, then use them for inference on the API host.",
    ),
    "who-can-see-your-data": PublicPage(
        template="public/who_can_see_your_data.html",
        title="Who can see your data?",
        description=(
            "Prompt TLS terminates inside an attested enclave running published source. "
            "The control plane never receives production inference prompt or output bodies; "
            "ordinary inference keeps no prompt or output logs. "
            "Anyone can verify the running image against the published release."
        ),
    ),
    "docs/claude-code": PublicPage(
        template="public/claude_code_docs.html",
        title="Use Claude Code through TrustedRouter",
        description=(
            "Keep the same Claude Code with one TrustedRouter key, Claude models from multiple providers, "
            "and per-key spend caps. Connect through the Anthropic Messages API with two environment variables."
        ),
        faq_items=(
            ("How do I point Claude Code at a gateway, proxy or router?",
             "Set ANTHROPIC_BASE_URL to https://api.trustedrouter.com and "
             "ANTHROPIC_AUTH_TOKEN to your TrustedRouter API key. Claude Code's default model IDs are accepted "
             "for listed models that Anthropic serves directly. For any other Claude model, set the alias variables "
             "(ANTHROPIC_DEFAULT_OPUS_MODEL, ANTHROPIC_DEFAULT_SONNET_MODEL, ANTHROPIC_DEFAULT_HAIKU_MODEL and "
             "ANTHROPIC_DEFAULT_FABLE_MODEL) or ANTHROPIC_MODEL to listed IDs, which carry the "
             "anthropic/ prefix."),
            ("What ANTHROPIC_BASE_URL should Claude Code use?",
             "Use ANTHROPIC_BASE_URL=https://api.trustedrouter.com without /v1; the client appends /v1/messages. "
             "Set ANTHROPIC_AUTH_TOKEN to your TrustedRouter key. To pick a Claude model, ANTHROPIC_MODEL takes a "
             "listed ID with the anthropic/ prefix, or Anthropic's own ID for a listed model that Anthropic "
             "serves directly."),
            ("Can I set a Claude Code spend limit per key?",
             "Yes: use a dedicated TrustedRouter key as ANTHROPIC_AUTH_TOKEN with daily, weekly or monthly limits. "
             "Strict mode includes outstanding estimates; actual charges can exceed estimates."),
            ("What does Claude Code cost per session?",
             "Add up the input and output tokens of every request in the session and multiply by the model's "
             "price per million. The guide works an example of 50 requests at current prices for the cheapest "
             "listed Claude model and the newest Opus; listed prices already include the 5.5% fee. "
             "Usage is metered against the key set in ANTHROPIC_AUTH_TOKEN."),
            ("Can Claude Code use DeepSeek, GLM or Kimi through TrustedRouter?",
             "Yes. Set ANTHROPIC_MODEL and the alias variables to a catalog ID such as deepseek/deepseek-v4.1-flash. "
             "Reading and editing files and running commands work. Image input and Claude Code's web search "
             "do not, and Anthropic does not support running Claude Code on other models. OpenCode takes the same key."),
        ),
    ),
    "docs/opencode": PublicPage(
        template="public/opencode.html",
        title="OpenCode with TrustedRouter: API key, models and config",
        description="Set up OpenCode with TrustedRouter: API keys, full-catalog model discovery, seven built-in aliases, V2 and 1.x configs, and OpenRouter switching.",
        faq_items=(
            ("How do I connect a TrustedRouter API key in OpenCode?",
             "Create a key at Console → API Keys, run /connect, choose TrustedRouter, "
             "enter the key, then run /models. A saved account takes precedence over "
             "TRUSTEDROUTER_API_KEY in the server environment."),
            ("Why is the OpenCode selector trustedrouter/trustedrouter/zdr?",
             "The first trustedrouter is the OpenCode provider ID. Everything after "
             "the first slash is the TrustedRouter model ID, trustedrouter/zdr."),
            ("How do I see every TrustedRouter model in OpenCode?",
             "On OpenCode 2.6 or later, add a discovery block with format openrouter "
             "and path /v1/models to the trustedrouter provider in opencode.jsonc, "
             "then restart OpenCode. The model list then shows every text-output model. "
             "Earlier versions need each model added to the models map."),
        ),
    ),
    "docs/opencode-deepseek": PublicPage(
        template="public/opencode_deepseek.html",
        title="DeepSeek in OpenCode: direct, OpenRouter or TrustedRouter",
        description="Compare three DeepSeek routes in OpenCode, with exact selectors, credentials, V2 and 1.x configuration, and TrustedRouter provider prices.",
        faq_items=(
            ("How do I use DeepSeek directly in OpenCode?",
             "DeepSeek recommends OpenCode v1.18.30 or later. Run /connect, select "
             "deepseek, enter a DeepSeek key, then select DeepSeek-V4-Flash."),
            ("How do I use DeepSeek through TrustedRouter in OpenCode?",
             "Connect TrustedRouter and add deepseek/deepseek-v4.1-flash to its models "
             "map, then select trustedrouter/deepseek/deepseek-v4.1-flash."),
        ),
    ),
    "docs/deepseek-harness": PublicPage(
        template="public/deepseek_harness_docs.html",
        title="DeepSeek Harness with TrustedRouter: setup and models",
        description="Add TrustedRouter to DeepSeek Harness as a custom model API and keep prompts on confidential GPUs with trustedrouter/trusted.",
        faq_items=(
            ("How do I use TrustedRouter in DeepSeek Harness?",
             "Open Settings, Models, Add model provider, and choose Custom model API. Enter the "
             "Provider ID trustedrouter, the base URL https://api.trustedrouter.com/v1, the "
             "OpenAI Chat Completions protocol and a TrustedRouter key, then fetch models."),
            ("Which providers serve DeepSeek through TrustedRouter?",
             "A specific model ID can be served by any provider on its model page. For private "
             "work, choose trustedrouter/trusted: it runs only on Trusted-tier confidential "
             "endpoints from Tinfoil, Privatemode and Maple, prefers DeepSeek V4.1 Flash, and fails "
             "instead of falling back to a less private provider. trustedrouter/e2e also "
             "stays on confidential providers, across a wider set of them. Both choose the model too."),
        ),
    ),
    "docs/gomodel": PublicPage(
        template="public/gomodel_docs.html",
        title="GoModel with TrustedRouter: setup and models",
        description="Use TrustedRouter as an upstream in the GoModel AI gateway: set TRUSTEDROUTER_API_KEY or config.yaml, choose a model or privacy pool, and track cost.",
        faq_items=(
            ("How do I use TrustedRouter in GoModel?",
             "Set TRUSTEDROUTER_API_KEY in the environment that runs GoModel, or add a provider "
             "with type trustedrouter to config.yaml. GoModel then discovers TrustedRouter's "
             "models from the live catalog."),
            ("How do I send a GoModel request to TrustedRouter?",
             "Name a TrustedRouter model such as trustedrouter/auto, or prefix a catalog model "
             "with the provider name, as in trustedrouter/anthropic/claude-sonnet-4.6."),
        ),
    ),
    "docs/agentrun": PublicPage(
        template="public/agentrun_docs.html",
        title="AgentRun with TrustedRouter: model gateway setup",
        description="Run AgentRun's pi, Codex, OpenCode and Claude harnesses on one TrustedRouter key: save it as the model gateway, pick a default model, and choose who sees prompts.",
        faq_items=(
            ("How do I use TrustedRouter in AgentRun?",
             "Open Settings, Model keys, and choose Use a model gateway. Enter the address "
             "https://api.trustedrouter.com/v1 and a TrustedRouter key, choose Test, pick a "
             "default model such as openai/gpt-6.1-terra, and save."),
            ("Does AgentRun's Claude harness work through TrustedRouter?",
             "Yes. Name the model agent-model/anthropic/claude-sonnet-5.5 so it goes through the "
             "gateway, or set ANTHROPIC_BASE_URL to https://api.trustedrouter.com and "
             "ANTHROPIC_API_KEY to a TrustedRouter key where AgentRun starts."),
        ),
    ),
    "docs/term-llm": PublicPage(
        template="public/term_llm_docs.html",
        title="term-llm with TrustedRouter: config and models",
        description="Add TrustedRouter to term-llm as an OpenAI-compatible provider: one config.yaml block, live model listing, and a choice of who sees your prompts.",
        faq_items=(
            ("How do I use TrustedRouter in term-llm?",
             "Add a provider named trustedrouter to ~/.config/term-llm/config.yaml with type "
             "openai_compatible, base_url https://api.trustedrouter.com/v1 and api_key "
             "${TRUSTEDROUTER_API_KEY}, then run term-llm ask --provider trustedrouter followed by a prompt."),
            ("How do I pick a TrustedRouter model in term-llm?",
             "Put the model ID after the provider name and a colon, as in "
             "trustedrouter:anthropic/claude-sonnet-5.5 or trustedrouter:trustedrouter/confidential. "
             "term-llm models --provider trustedrouter lists the live catalog."),
        ),
    ),
    "docs/freefall": PublicPage(
        template="public/freefall_docs.html",
        title="Freefall with TrustedRouter: setup and models",
        description="Run the Freefall voice and screen agent on TrustedRouter through its OpenAI-compatible provider, and choose which providers may see your screenshots.",
        faq_items=(
            ("How do I use TrustedRouter in Freefall?",
             "In ~/.config/freefall/config.toml, set openai-compatible under [base_urls] to "
             "https://api.trustedrouter.com/v1 and under [keys] to TRUSTEDROUTER_API_KEY, then run "
             "Freefall with --provider openai-compatible:google/gemini-3.1-flash-lite."),
            ("Does the Freefall macOS app work with TrustedRouter?",
             "Yes. Start the brain yourself with freefall serve --provider "
             "openai-compatible:<model id> and the app connects to it instead of starting its own."),
        ),
    ),
    "docs/open-multi-agent": PublicPage(
        template="public/open_multi_agent_docs.html",
        title="open-multi-agent with TrustedRouter: setup and models",
        description="Point open-multi-agent at TrustedRouter with provider openai and a baseURL, give each agent its own model, and lock egress to one endpoint.",
        faq_items=(
            ("How do I use TrustedRouter in open-multi-agent?",
             "Create the orchestrator with defaultProvider 'openai', defaultBaseURL "
             "https://api.trustedrouter.com/v1 and defaultApiKey set to your TrustedRouter key. "
             "Every agent that doesn't set its own endpoint inherits it."),
            ("Can each open-multi-agent agent use a different TrustedRouter model?",
             "Yes. Set model on each agent, such as deepseek/deepseek-v4.1-flash for a writer and "
             "openai/gpt-6.1-terra for a reviewer. They share the TrustedRouter endpoint and key."),
        ),
    ),
    "docs/paperclip": PublicPage(
        template="public/paperclip_docs.html",
        title="Paperclip with TrustedRouter: setup and models",
        description="Connect Paperclip's Codex, Claude Code, OpenCode and Hermes agents to TrustedRouter: which connection to pick, the base URL for each, and model IDs.",
        faq_items=(
            ("How do I use TrustedRouter in Paperclip?",
             "In Plugins, add a custom API connection with your TrustedRouter key: Responses API for "
             "Codex or Chat Completions API for OpenCode and Hermes, both with base URL "
             "https://api.trustedrouter.com/v1. Then pick that connection on the agent."),
            ("Which base URL do Claude Code agents in Paperclip need?",
             "Use the Messages API connection with https://api.trustedrouter.com and no /v1, because "
             "Claude Code adds /v1/messages itself."),
        ),
    ),
    "docs/herdr": PublicPage(
        template="public/herdr_docs.html",
        title="Herdr with TrustedRouter: setup and models",
        description="Start Claude Code, OpenCode or Codex on TrustedRouter from Herdr with our add-on: setup for the desktop app and the terminal version, and models.",
        faq_items=(
            ("How do I use TrustedRouter in Herdr?",
             "Install the TrustedRouter for Herdr add-on from github.com/Lore-Hex/trustedrouter-herdr, "
             "add your TrustedRouter key once, then start Claude Code, OpenCode or Codex from it. "
             "Each agent opens in a new tab."),
            ("Does the add-on change my Claude Code, OpenCode or Codex settings?",
             "No. It passes its settings only to the agent it starts. Agents you start any other way "
             "keep using your own settings and login."),
        ),
    ),
    "docs/capy": PublicPage(
        template="public/capy_docs.html",
        title="Capy with TrustedRouter: setup and models",
        description="Connect TrustedRouter to Capy as a custom OpenAI-compatible endpoint, add any catalog model by ID, and choose which providers see your code.",
        faq_items=(
            ("How do I use TrustedRouter in Capy?",
             "In Capy, open Settings, Models, Add connection, and choose Use a custom endpoint. "
             "Set the base URL to https://api.trustedrouter.com/v1, paste a TrustedRouter key, "
             "choose Test, keep Chat completions and choose Connect."),
            ("Why does Capy show only some TrustedRouter models?",
             "Capy turns on the models that match its own catalog. Add any other TrustedRouter "
             "model, such as trustedrouter/confidential, with Add model and its full ID."),
            ("Does Capy charge for tokens served through TrustedRouter?",
             "No. Capy doesn't charge for tokens served by your own connection; TrustedRouter "
             "bills them. Cloud threads still need a Capy plan or credits for machine time."),
        ),
    ),
    "docs/cline": PublicPage(
        template="public/cline_docs.html",
        title="Cline with TrustedRouter: setup and models",
        description="Use TrustedRouter in Cline after Cline credits end: pick the built-in provider, paste a key and choose a model, in the editor or the terminal.",
        faq_items=(
            ("How do I use TrustedRouter in Cline?",
             "Open Cline's settings, set API Provider to TrustedRouter, paste a TrustedRouter key "
             "and choose a model. In the terminal, run cline auth -p trustedrouter with your key "
             "and a model ID."),
            ("Why does Cline show $0 for TrustedRouter models?",
             "Cline doesn't have their prices. You are still charged the price of the model that "
             "answers. TrustedRouter's Observability page shows what each request cost."),
        ),
    ),
    "docs/omnara": PublicPage(
        template="public/omnara_docs.html",
        title="Omnara with TrustedRouter: agent setup",
        description="Add TrustedRouter to Omnara as a custom endpoint, choose a low-cost or confidential model, and use it in an agent config.",
        faq_items=(
            ("How do I use TrustedRouter with Omnara?",
             "In Models, add a provider with Custom endpoint, the OpenAI Chat Completions format, base URL "
             "https://api.trustedrouter.com/v1 and your TrustedRouter key. Then add a model and name both "
             "in the agent config."),
            ("Why does Omnara show $0 for TrustedRouter models?",
             "In our test Omnara had no price for the model. You are still charged. Set a spend limit on "
             "your TrustedRouter key, or add prices to the model in Omnara so its budgets count them."),
        ),
    ),
    "docs/strix": PublicPage(
        template="public/strix_docs.html",
        title="Strix with TrustedRouter: AI pentest setup",
        description="Run Strix security scans on TrustedRouter with three environment variables, open-weight models and a spend limit on the key.",
        faq_items=(
            ("How do I use TrustedRouter with Strix?",
             "Set LLM_API_BASE to https://api.trustedrouter.com/v1, LLM_API_KEY to your TrustedRouter "
             "key, and STRIX_LLM to openai/ followed by a TrustedRouter model ID, such as "
             "openai/z-ai/glm-5.3."),
            ("How do I cap what a Strix scan costs?",
             "Set a daily spend limit on the TrustedRouter key. Strix's own --max-budget uses one "
             "fixed price for the model, but what you pay depends on which provider answers."),
        ),
    ),
    "docs/coder": PublicPage(
        template="public/coder_docs.html",
        title="Coder Agents with TrustedRouter: setup",
        description="Add TrustedRouter to self-hosted Coder Agents as an OpenAI Compatible provider, then add models by ID for each organization.",
        faq_items=(
            ("How do I use TrustedRouter with Coder Agents?",
             "A deployment admin adds an OpenAI Compatible provider in Admin settings, AI, Providers, "
             "with base URL https://api.trustedrouter.com/v1 and a TrustedRouter key, then adds "
             "models by ID."),
            ("Do prompts stay inside my network?",
             "Not with a hosted model. Coder runs the agents on your servers, but prompts go to "
             "TrustedRouter and the provider that answers. Use a model you host if nothing may leave."),
        ),
    ),
    "docs/sonarqube": PublicPage(
        template="public/sonarqube_docs.html",
        title="SonarQube Server with TrustedRouter: setup",
        description="Connect SonarQube Server's AI agents to TrustedRouter with the Custom LLM provider type, and choose a model for each agent.",
        faq_items=(
            ("How do I use TrustedRouter with SonarQube Server?",
             "An Instance Admin adds a Custom provider under Administration, Configuration, AI "
             "capabilities, LLM providers, with endpoint https://api.trustedrouter.com/v1 and a "
             "TrustedRouter key. Then each agent picks a model by ID."),
            ("Does AI CodeFix use the TrustedRouter provider?",
             "No. Sonar's docs say AI CodeFix has its own configuration and doesn't use the LLM "
             "providers list."),
        ),
    ),
    "docs/claude-desktop": PublicPage(
        template="public/claude_desktop_docs.html",
        title="Claude Desktop with TrustedRouter: gateway setup",
        description="Point Claude Desktop's Chat, Cowork and Code sessions at TrustedRouter as an LLM gateway, with per-key spend limits and one bill.",
        faq_items=(
            ("How do I use TrustedRouter in Claude Desktop?",
             "Turn on Developer mode, open Developer, Configure Third-Party Inference, and choose Gateway. "
             "Set the gateway base URL to https://api.trustedrouter.com without /v1, paste a TrustedRouter key, "
             "use the bearer auth scheme with a static API key, then choose Apply Changes and Save & Restart."),
            ("Which models work in Claude Desktop through TrustedRouter?",
             "Use Claude models, such as anthropic/claude-sonnet-5.5. TrustedRouter's Messages API accepts other "
             "models, but Claude Desktop's model picker shows only IDs it recognizes as Claude."),
            ("Is this the same as the Claude Code setup?",
             "No. Claude Code in a terminal reads ANTHROPIC_BASE_URL and ANTHROPIC_AUTH_TOKEN. Claude Desktop "
             "takes the same base URL and key in its third-party inference settings."),
        ),
    ),
    "llm-gateway-pricing": PublicPage(
        template="public/llm_gateway_pricing.html",
        title="LLM gateway pricing: fees, markup and a worked example",
        description="OpenRouter and Cloudflare charge 5% to 8% on credits; Vercel has no gateway fee; TrustedRouter adds 5.5% to tokens with no monthly or seat fee.",
        faq_items=(
            ("What is the cheapest OpenAI-compatible LLM gateway?",
             "Self-hosted LiteLLM has no gateway fee; include infrastructure costs. "
             "For $100.00 of inference in gateway fee terms on fully spent credits, Vercel "
             "costs $100.00, Cloudflare Unified Billing and OpenRouter crypto $105.00, "
             "TrustedRouter and OpenRouter Standard $105.50, and OpenRouter Business $108.00."),
            ("Which LLM gateways show per-request cost?",
             "TrustedRouter, OpenRouter, LiteLLM, Portkey (Prisma AIRS AI Gateway), "
             "Cloudflare AI Gateway and Vercel AI Gateway expose request cost or spend "
             "views. Some show calculated estimates rather than settled charges."),
            ("Is an LLM gateway worth the markup versus calling the provider directly?",
             "Direct is cheaper by the fee for one provider and unchanged usage. "
             "For several providers, fallback, one bill and per-key budgets can justify "
             "a gateway's fee; compare the all-in cost for your workload."),
        ),
    ),
    "docs/cut-llm-api-costs": PublicPage(
        template="public/cut_llm_api_costs.html",
        title="Cut LLM API costs without rewriting your code",
        description="Keep your OpenAI SDK, change the base URL and model, and compare cheaper models, fallback, quality escalation, caching and 50% native Batch discounts.",
        faq_items=(
            ("How can I cut AI API costs without rewriting code?",
             "Keep the OpenAI SDK request shape, configure the TrustedRouter base URL "
             "and credential, and choose a cheaper model for suitable tasks. Compare "
             "the 80/20 model allocation and eligible 50% native Batch discount."),
            ("How do I route to cheaper models and fall back to premium ones?",
             "Put the cheaper model in model and the premium model in models. "
             "TrustedRouter tries them in order for serving failures. Quality "
             "escalation needs application validation and can bill both calls."),
        ),
    ),
    "docs/simple-start": PublicPage(
        template="public/simple_start.html",
        title="Call one model, nothing else",
        description=(
            "Call one model on one provider with an OpenAI-compatible API key. "
            "Start with curl or Python, with automatic selection and fallback disabled."
        ),
    ),
    "docs/provider-routing": PublicPage(
        template="public/provider_routing.html",
        title="Provider Routing And Pinning",
        description=(
            "Pin, prefer, or exclude providers per request with the OpenRouter-compatible "
            "provider object: only, ignore, order, allow_fallbacks, sort, max_price, "
            "require_parameters, ZDR, and hard filters that fail closed."
        ),
    ),
    "docs/receipts": PublicPage(
        template="public/receipts.html",
        title="Signed Inference Receipts",
        description=(
            "Opt into a signed, offline-verifiable receipt on any inference call: exact "
            "request and response hashes, the routed model and provider, the upstream "
            "verification tier, and a signing key committed into hardware attestation."
        ),
    ),
    "docs/telemetry": PublicPage(
        template="public/telemetry.html",
        title="Client Reliability Telemetry",
        description=(
            "See exactly what TrustedRouter SDKs measure for client-observed reliability, "
            "what they never send, how long metadata is retained, and how to opt out."
        ),
    ),
    "docs/prompt-caching": PublicPage(
        template="public/prompt_caching.html",
        title="Prompt Caching For Lower LLM Costs",
        description=(
            "Reuse stable prompt prefixes through provider native caches, inspect cached "
            "token usage, and preserve the real-time inference content-stateless boundary."
        ),
    ),
    "docs/batch": PublicPage(
        template="public/batch.html",
        title="OpenRouter-Compatible Batch API Quickstart",
        description=(
            "Submit OpenRouter-compatible inline batches through the attested "
            "TrustedRouter gateway, or send end-to-end encrypted batches with an SDK."
        ),
        faq_items=(
            (
                "Does TrustedRouter support the OpenRouter Batch API?",
                "Yes. Submit an inline request to POST /api/beta/batches, then poll GET /api/beta/batches/{id} with the same API key. Switch the hostname and API key in an existing compatible integration; no JSONL upload is required. An integration switched this way sends unsealed batches; sealed batches have their own request format, described under Sealed batches on this page.",
            ),
            (
                "Are batches end-to-end encrypted?",
                "Sealed batches are. The Python, JavaScript, Go, Java, Rust, or Swift SDK encrypts each request on your machine, a confidential provider runs it by default, and each answer comes back encrypted to your key. The Providers card on this page says how to allow other providers, and what they can see. A batch that you send as plain JSON is unsealed: it travels over TLS, and the attested gateway encrypts it before storing it.",
            ),
            (
                "Which endpoints can I use in a batch?",
                "Batch items support Chat Completions, Responses, Anthropic Messages, and Embeddings. Streaming, file uploads, listing, and cancellation are not supported by this beta.",
            ),
            (
                "Does the Batch API retain prompts and outputs?",
                "Batch is an opt-in encrypted-retention mode. An unsealed batch's artifacts are encrypted inside the attested gateway; a sealed batch is end-to-end encrypted, as described under Sealed batches on this page. Each stored part of a batch becomes eligible for automatic deletion 30 days after it was written, and storage deletes it at some time after that. Eligible provider-native execution, which is never sealed, has an additional provider retention boundary; review the retention and eligibility details on this page before submitting confidential content.",
            ),
        ),
    ),
    "docs/decide": PublicPage(
        template="public/decide.html",
        title="Decision Models API: Typed Answers With Probabilities",
        description=(
            "POST /api/alpha/decide takes state plus typed boolean, choice, and score questions "
            "and returns verified answers with probabilities. Use trev-1.0, Jev, or any "
            "chat model through the attested TrustedRouter gateway."
        ),
    ),
    "docs/web-search": PublicPage(
        template="public/web_search.html",
        title="Responses API Web Search",
        description=(
            "Use OpenAI-compatible web_search tools inside the attested TrustedRouter "
            "gateway with citations, source controls, streaming events, and explicit privacy limits."
        ),
    ),
    "docs/video": PublicPage(
        template="public/video.html",
        title="Video Generation API",
        description=(
            "Generate Seedance, Veo, Runway, Kling, Wan, Vidu, PixVerse, "
            "LTX, Gemini Omni, and Hailuo 3 video through the attested "
            "TrustedRouter API with exact quoted billing."
        ),
    ),
    "docs/agent-setup": PublicPage(
        template="public/agent_setup.html",
        title="Agent Router Base URL: Claude Code & Codex",
        description=(
            "Set the TrustedRouter base URL for Claude Code, Codex, Cursor, and OpenAI "
            "or Anthropic SDK agents. Copy env vars, smoke tests, and model aliases."
        ),
        faq_items=(
            (
                "What base URL should an OpenAI-compatible agent use?",
                "Use https://api.trustedrouter.com/v1. Keep the OpenAI SDK and set OPENAI_API_KEY to your TrustedRouter key. The older https://api.quillrouter.com/v1 hostname remains a permanent working alias.",
            ),
            (
                "What base URL should an Anthropic-compatible agent use?",
                "Use https://api.trustedrouter.com without /v1, and set ANTHROPIC_API_KEY to your TrustedRouter key. Anthropic SDKs append their own Messages API path.",
            ),
            (
                "What is the EU agent router base URL?",
                "Use https://api-europe-west4.quillrouter.com/v1 for OpenAI-compatible requests and choose trustedrouter/eu for EU-focused routing. Add provider.only when your policy requires a strict provider allowlist.",
            ),
        ),
    ),
    "docs/mcp": PublicPage(
        template="public/mcp.html",
        title="TrustedRouter MCP Server",
        description=(
            "Connect coding agents to TrustedRouter's live model catalog, provider posture, "
            "credits, docs, and safe test inference over MCP."
        ),
    ),
    "docs/notify": PublicPage(
        template="public/notify.html",
        title="Notify API \u2014 Reach a Human From Your Agent",
        description=(
            "Send a push, email, SMS, or phone call to your own account owner from an agent, "
            "using the same TrustedRouter API key. Push is free; delivery-only billing."
        ),
    ),
    "docs/evals": PublicPage(
        template="public/evals.html",
        title="TrustedRouter Evals Guide",
        description=(
            "Run repeatable model evaluations through one OpenAI-compatible API and compare "
            "providers, privacy posture, latency, reliability, token usage, quality, and cost."
        ),
    ),
    "docs/provider-conformance": PublicPage(
        template="public/provider_conformance.html",
        title="Provider Conformance Suite",
        description=(
            "Run the public TrustedRouter provider conformance suite against an "
            "OpenAI-compatible endpoint before applying to the marketplace."
        ),
    ),
    "docs/synth": PublicPage(
        template="public/fusion.html",
        og_card="synth.png",
        title="TrustedRouter Synth",
        description=(
            "Run a panel of models inside the attested gateway, then use judge and final "
            "fallbacks to return one OpenAI-compatible answer."
        ),
    ),
    "docs/x402": PublicPage(
        template="public/x402.html",
        title="x402 Stablecoin Funding For Agents",
        description=(
            "Let agents add TrustedRouter prepaid credits with Stripe x402 while "
            "prompt traffic stays inside the attested API gateway."
        ),
    ),
    "index": PublicPage(
        template="public/token_index.html",
        og_card="index.png",
        og_alt="NYTE Token Index: what AI inference costs, per billion tokens",
        title="NYTE Token Index: AI Inference Prices",
        description=(
            "The NYTE Token Index tracks what AI inference costs in US dollars per billion tokens, "
            "with SOTA, Advanced, Professional and Efficient grade indices."
        ),
    ),
    "green-tokens": PublicPage(
        template="public/green_tokens.html",
        og_card="green-tokens.png",
        og_alt="TrustedRouter Green Tokens: renewable-powered AI inference",
        title="Green Tokens: Renewable-Powered AI Inference",
        description="Run AI on renewable-powered inference with trustedrouter/green. A growing model catalog, streaming, published energy policies and one TrustedRouter API key.",
        faq_items=(
            ("What does 100% renewable mean here?", "Eligible providers publish a commitment to 100% renewable inference electricity. This provider-declared claim covers electricity used by inference servers. Model training, hardware manufacturing, your network and routing infrastructure have separate energy footprints."),
            ("What happens if a green route is unavailable?", "TrustedRouter can try another eligible model route within the renewable-powered provider pool. If none can serve the request, it returns an error. It does not silently switch to an unqualified provider."),
            ("Does green mean end-to-end confidential inference?", "Energy sourcing and hardware confidentiality are different. Green tokens select for renewable inference electricity. Check each provider's privacy and hardware-verification status in the catalog; the green alias itself makes an energy commitment, rather than a confidential-compute commitment."),
            ("How is usage priced?", "The selected model's provider rate and TrustedRouter's normal inference fee apply. Published prices are in US dollars, with currency conversion where needed. Current model prices are in the catalog. Green routing is included in the normal fee."),
        ),
    ),
    "eu": PublicPage(
        template="public/eu.html",
        og_card="eu.png",
        title="EU LLM Gateway Base URL & Data Residency",
        description=(
            "Use the Europe West EU LLM gateway base URL with OpenAI-compatible APIs, "
            "EU-focused routes, data-residency controls, and no prompt logs."
        ),
        faq_items=(
            (
                "What is an EU LLM gateway?",
                "An EU LLM gateway accepts your API connection in a European region, authenticates and routes the request there, and forwards it only to eligible model providers. TrustedRouter's Europe West gateway terminates TLS inside the same attested open-source workload as its other regional gateways.",
            ),
            (
                "Which URL should European applications use?",
                "Use https://api-europe-west4.quillrouter.com/v1 as the OpenAI-compatible base URL. The trustedrouter/eu model alias prefers EU and privacy-forward routes. The eu.trustedrouter.com hostname is the Europe-focused product and setup page.",
            ),
            (
                "Does the EU gateway guarantee EU data residency?",
                "The regional gateway keeps the TrustedRouter routing hop in Europe, but an upstream provider can process outside the EU. For a hard residency policy, combine the EU gateway with provider.only and a contractually approved provider allowlist. The router fails closed when no allowed route is available.",
            ),
            (
                "Can I require zero data retention on the EU gateway?",
                "Yes. Use trustedrouter/zdr or set provider.min_privacy to zdr. This is separate from geography: the EU hostname controls the gateway region, while the privacy filter controls which downstream provider routes are eligible.",
            ),
        ),
    ),
    "trustedos": PublicPage(
        template="public/trustedos.html",
        title="TrustedOS: The OS for AI Clouds",
        description=(
            "Dynamo and vLLM schedule your GPUs. TrustedOS runs your inference "
            "business: attested capacity, objective routing, metering, and "
            "high-margin composite models on your hardware."
        ),
        faq_items=(
            (
                "Isn't NVIDIA Dynamo already the 'inference OS'?",
                "Keep Dynamo — and vLLM, SGLang, llm-d. They schedule GPUs inside "
                "your cluster: batching, KV cache, disaggregation. TrustedOS is the "
                "layer above: objective routing across capacity, composite models, "
                "metering, trust tiers, and demand. They compose; they don't compete.",
            ),
            (
                "We run custom silicon, not GPUs. Does this apply?",
                "Yes — but differently. Wafer-scale and dataflow architectures have "
                "no CUDA-style kernels, so we don't pitch kernel optimization there. "
                "For non-GPU fleets TrustedOS brings objective routing, fast model "
                "onboarding, and composite-model demand that fans inner calls onto "
                "your capacity.",
            ),
            (
                "What can we offer today?",
                "Objective routing (price/throughput/latency with fallbacks), "
                "privacy-tier routing (zdr/e2e/eu), composite models, "
                "prepaid metering with per-key budgets, BYOK, and multi-region "
                "attested gateways on two clouds. Self-hosted TrustedOS, marketplace "
                "payouts, and per-model kernels (private beta) extend the platform "
                "from there.",
            ),
            (
                "Is the code open?",
                "Yes. The control plane and gateway are open source under Apache-2.0. "
                "You can inspect, modify, and run them in production.",
            ),
            (
                "How do we start?",
                "Use the form on the TrustedOS page. Tell us what you run and what "
                "you'd like to offer — host composite models under your brand, or "
                "qualify capacity for the attested trust tier — and we'll get your "
                "capacity and models online.",
            ),
        ),
    ),
    "security": PublicPage(
        template="public/security.html",
        title="Security",
        description=(
            "Review TrustedRouter security boundaries, confidential compute, live attestation, "
            "prompt handling, metadata logs, API key storage, provider trust, and incident controls."
        ),
    ),
    # SEO landing pages — top-level slugs target high-intent buyer
    # queries. Each one is a self-contained sales surface: H2 above the
    # fold, one runnable code sample, one comparison table, a clear
    # CTA to /chat. Internal-link target for the marketing-grid cards
    # on /, /compare/openrouter, and the related landing pages.
    "digitalocean-vs-openrouter": PublicPage(
        template="public/seo_digitalocean_vs_openrouter.html",
        title="DigitalOcean vs OpenRouter for LLM APIs",
        description=(
            "Compare DigitalOcean Gradient AI and OpenRouter for serverless inference. Check API endpoints, "
            "model IDs, token costs and what happens when a provider fails."
        ),
        faq_items=(
            (
                "Can I use OpenRouter from a DigitalOcean Droplet?",
                "Yes. Your app can run on a Droplet and send HTTPS requests to OpenRouter. "
                "Keep the router key on the server and budget separately for hosting and inference.",
            ),
            (
                "Can I keep my OpenAI SDK when I switch?",
                "For a basic chat request, change the base URL, key and model ID together. "
                "Test streaming, tool calls and structured output individually before switching traffic.",
            ),
            (
                "Which is cheaper for a chatbot?",
                "Use your own input and output mix. A low input rate matters more for long documents, "
                "while a low output rate matters more for long answers. Compare the cost per accepted answer.",
            ),
        ),
    ),
    "openrouter-alternative": PublicPage(
        template="public/seo_openrouter_alternative.html",
        og_card="openrouter-alternative.png",
        title="OpenRouter Alternatives: OpenAI-Compatible Hosted APIs",
        description=(
            "Compare OpenAI-compatible hosted APIs, gateway fees and privacy controls. "
            "See how to switch from OpenRouter, test a streaming request and check fallback routes."
        ),
        faq_items=(
            (
                "What is the best OpenRouter alternative in 2026?",
                "For most teams leaving OpenRouter, TrustedRouter. It keeps the same OpenAI-compatible, one-endpoint access to [[catalog-models]] from 100+ providers, and adds a hardware-attested gateway that never logs prompts, an EU gateway on every account, and a 5.5% fee that falls as low as 0.1% at enterprise scale.",
            ),
            (
                "Which OpenRouter alternative works most like OpenRouter?",
                "TrustedRouter. Like OpenRouter, it's a hosted marketplace: one wallet of prepaid credits, one API key and one OpenAI-compatible endpoint for [[catalog-models]] from 100+ providers, with automatic failover and OpenRouter-style routing fields. Most other alternatives are gateways that sit in front of provider accounts you open and pay for separately.",
            ),
            (
                "Is TrustedRouter cheaper than OpenRouter?",
                "TrustedRouter charges provider prices plus 5.5% on text and embedding models, with no subscription. OpenRouter charges 5.5% on credit purchases on its Standard plan and 8% on Business, the plan that includes EU in-region routing. TrustedRouter's fee falls with volume, to as low as 0.1% at enterprise scale.",
            ),
            (
                "What is the easiest OpenRouter alternative to migrate to?",
                "TrustedRouter. Change the base URL to https://api.trustedrouter.com/v1 and swap the API key. The OpenAI SDK stays, and OpenRouter-style routing fields such as provider.order, provider.only and provider.ignore are accepted. Teams spending more than $100 a month can request migration credits, granted by approval.",
            ),
            (
                "Which OpenRouter alternative is best for privacy?",
                "TrustedRouter publishes a hardware attestation of the exact build handling your requests, which none of the other hosted gateways here offers, and that build never logs prompts or outputs. Each route is labeled for zero retention and confidential compute, and a privacy floor makes a request fail rather than fall back to a weaker route.",
            ),
            (
                "Is there a European alternative to OpenRouter?",
                "TrustedRouter runs an EU gateway that every account can use: authentication, policy checks, provider selection and streaming start in Europe. The trustedrouter/eu model routes to an EU-focused provider set led by Mistral, and you can restrict requests to providers you've approved so nothing routes outside your list. OpenRouter offers in-region routing only on its Business and Enterprise plans.",
            ),
            (
                "Is there a free OpenRouter alternative?",
                f"TrustedRouter gives eligible new accounts {STARTER_CREDIT_OFFER} with no card required, and there's no subscription after that: you pay provider prices plus a 5.5% fee on text and embedding models. Teams spending more than $100 a month on LLMs can request migration credits, granted by approval.",
            ),
            (
                "What is the best OpenRouter alternative for Cursor, Claude Code or Codex?",
                "TrustedRouter. Its agent setup guide covers Codex, Claude Code, Cursor and eval runners, so your coding agent gets one key for [[catalog-models]] with automatic failover, including open models that cost far less than frontier list prices. Requests run through the same attested gateway, which never logs your code or prompts.",
            ),
            (
                "Which OpenRouter alternative can I self-host?",
                "TrustedRouter publishes its gateway and control plane under Apache-2.0. You can run them in your own network. LiteLLM's open-source proxy is self-hosted, so you operate and secure it yourself.",
            ),
            (
                "Can I keep using the OpenAI SDK?",
                "Yes. Change the base URL and API key and your existing OpenAI SDK code runs through TrustedRouter. Test any advanced fields your app depends on, such as tool calls or streaming events.",
            ),
            (
                "What is happening to OpenRouter?",
                "Stripe agreed to acquire OpenRouter, announced August 19, 2026. OpenRouter said it would keep operating under the same name, product and roadmap.",
            ),
        ),
    ),
    "private-llm-api": PublicPage(
        template="public/seo_private_llm_api.html",
        og_card="private-llm-api.png",
        title="Private LLM API: No Prompt Logs, Verifiable, [[catalog-models]]",
        description=(
            "One OpenAI-compatible API for [[catalog-models]]. TrustedRouter keeps no prompt or "
            "output logs; pin zero-retention providers and verify the gateway. Free to start."
        ),
    ),
    "openrouter-alternative/quickstart": PublicPage(
        template="public/experiment_openrouter_quickstart.html",
        title="Switch from OpenRouter in One Line",
        description=(
            "Keep your OpenAI SDK, create a TrustedRouter key, and make the first "
            "request through a private, hardware-attested gateway."
        ),
    ),
    "private-llm-api/quickstart": PublicPage(
        template="public/experiment_private_llm_quickstart.html",
        title="Private LLM API Quickstart",
        description=(
            "Make one OpenAI-compatible request through TrustedRouter's "
            "zero-data-retention route and verify the live gateway."
        ),
    ),
    "latest-model-apis": PublicPage(
        template="public/seo_latest_model_apis.html",
        title="Latest AI Model APIs: Kimi K3, GLM 5.2, DeepSeek V4",
        description=(
            "Call Kimi K3, GLM 5.2, DeepSeek V4, and Gemini 3.6 Flash through "
            "one OpenAI-compatible API with published pricing, privacy labels, and fallback."
        ),
        faq_items=(
            (
                "Which new AI models are available through TrustedRouter?",
                "Current highlighted routes include Kimi K3, GLM 5.2, DeepSeek V4 Pro and Flash, and Gemini 3.6 Flash. The live models catalog is the source of truth and lists [[catalog-models]], their providers, context limits, prices, and privacy posture.",
            ),
            (
                "Do I need a separate account for every model provider?",
                "No. Prepaid TrustedRouter credits provide one key and one OpenAI-compatible base URL across supported providers. Bring-your-own provider keys are also available when you prefer to keep a direct provider relationship.",
            ),
            (
                "Can I switch models without changing SDKs?",
                "Yes. Keep the OpenAI SDK and TrustedRouter base URL, then change only the model string. The same key can call Kimi K3, GLM 5.2, DeepSeek V4, Gemini 3.6 Flash, and the rest of the live catalog.",
            ),
            (
                "Does every model route have the same privacy guarantee?",
                "No. TrustedRouter itself keeps no prompt or output logs, always, while upstream provider behavior differs. Every route publishes its provider, Zero-Data-Retention status, and verified confidential-compute status so you can choose deliberately.",
            ),
        ),
    ),
    "hipaa-llm-api": PublicPage(
        template="public/seo_hipaa_llm_api.html",
        og_card="hipaa-llm-api.png",
        title="HIPAA-Compatible LLM Routing — TrustedRouter",
        description=(
            "An auditable LLM API for HIPAA covered entities. "
            "Attested gateway, open-source routing code, no prompt logs by construction."
        ),
    ),
    "llm-zero-data-retention": PublicPage(
        template="public/seo_zero_data_retention.html",
        og_card="llm-zero-data-retention.png",
        title="Zero Data Retention LLM API — Verifiable in Source",
        description=(
            "Zero data retention as a structural property of the open-source code, "
            "not just a contract clause. Multi-provider routing with the same posture."
        ),
    ),
    "verify-ai-model": PublicPage(
        template="public/verify_ai_model.html",
        title="How to Verify Which AI Model Your API Is Serving",
        description=(
            "Verify an LLM API with provider pinning, model precision evidence, signed receipts and confidential-compute attestation. A practical TrustedRouter checklist."
        ),
        faq_items=(
            (
                "Can I identify an AI model by asking it its name?",
                "No. A generated self-description is not authenticated evidence. Record the endpoint and route, inspect configuration evidence, and verify relevant attestations and signed records.",
            ),
            (
                "Does a signed receipt prove the exact model weights?",
                "It authenticates the gateway record and request/response integrity. Exact upstream weights require additional evidence that binds and enforces the model artifacts in the attested inference workload.",
            ),
            (
                "How does TrustedRouter help verify a model API?",
                "It provides explicit provider routing, published precision metadata for selected endpoints, opt-in signed receipts and verified confidential routes. Each proves or documents a different part of the request path.",
            ),
        ),
    ),
    "llm-model-substitution": PublicPage(
        template="public/llm_model_substitution.html",
        title="LLM Model Substitution: How to Evaluate an AI API",
        description=(
            "Understand model substitution, shadow API research and legitimate deployment changes. Learn how to evaluate providers with route controls and verifiable evidence."
        ),
        faq_items=(
            (
                "What is LLM model substitution?",
                "It is serving a different model or deployment from the one represented to a buyer. Disclosed routing, version updates and quantization should be distinguished from undisclosed substitution.",
            ),
            (
                "Do different outputs prove that an API is serving a fake model?",
                "No. Sampling, prompts, quantization, tools and serving settings can all change outputs. Repeated controlled tests can reveal differences but do not alone authenticate the weights.",
            ),
            (
                "Are third-party AI APIs inherently untrustworthy?",
                "No. Evaluate the individual route, disclosures and verification evidence. Research about sampled shadow APIs should not be generalized to every hosting provider or aggregator.",
            ),
        ),
    ),
    "confidential-inference-verification": PublicPage(
        template="public/confidential_inference_verification.html",
        title="Confidential Inference Verification: Attestation and Model Identity",
        description=(
            "Learn what confidential computing proves about AI inference. Check workload attestation, model artifact binding, encrypted channels and signed response receipts."
        ),
        faq_items=(
            (
                "Does confidential computing prove which AI model is running?",
                "Only when the verification design also binds and enforces the expected model artifacts in the measured serving workload. Hardware or gateway attestation alone does not prove arbitrary upstream weights.",
            ),
            (
                "What is the difference between a receipt and attestation?",
                "Attestation provides evidence about a measured execution environment. A signed inference receipt authenticates a request-specific gateway record. Both require verification, and neither should be given a broader scope than its claims.",
            ),
            (
                "Is TrustedRouter precision metadata runtime-verified?",
                "No. Each record is a dated description marked runtime_verified: false. Some rest on the provider's published serving code, others only on the provider's declaration. Use the sources, evidence type and review date alongside the route-specific attestation evidence.",
            ),
        ),
    ),
    "compare/bedrock-vs-vertex-ai-vs-azure-ai-foundry": PublicPage(
        template="public/cloud_inference_hub.html",
        title="Bedrock vs Vertex AI vs Azure AI Foundry: How to Choose",
        description=(
            "Compare Amazon Bedrock, Google Vertex AI and Microsoft Foundry by capacity, pricing, deployment and portability. See where TrustedRouter adds independent provider choice."
        ),
        faq_items=(
            (
                "Which cloud AI platform is best?",
                "Choose by workload: model quality, available capacity, governance, existing cloud integrations and total cost. TrustedRouter can add eligible provider routes alongside your current cloud rather than replacing its whole platform.",
            ),
            (
                "Are catalog counts directly comparable?",
                "No. A model catalog can contain hosted APIs, deployments you operate and multiple versions. Compare the exact running route, capacity and terms needed for your workload.",
            ),
            (
                "Can I use TrustedRouter alongside all three clouds?",
                "You can keep existing cloud integrations and use TrustedRouter for supported inference workloads. Check each model route and your procurement, privacy and jurisdiction requirements before shifting traffic.",
            ),
        ),
    ),
    "multi-cloud-llm-api": PublicPage(
        template="public/multi_cloud_llm_api.html",
        title="Multi-Cloud LLM API: Inference Without One-Cloud Dependence",
        description=(
            "Build a portable LLM inference workflow with TrustedRouter. Compare eligible providers, enforce privacy filters and test failover without replacing your cloud platform."
        ),
        faq_items=(
            (
                "Does an OpenAI-compatible API eliminate vendor lock-in?",
                "It reduces request-format integration work but does not eliminate model-specific behavior, cloud integrations or commercial commitments. Test tools, outputs and fallback routes before migration.",
            ),
            (
                "Can fallback change the model?",
                "It depends on the route and request configuration. Separate same-model provider fallback from different-model fallback, and evaluate substitute models before using them in production.",
            ),
            (
                "What should remain fixed during failover?",
                "Privacy, jurisdiction, model capabilities, price limits and the overall request deadline should remain explicit. Do not loosen hard requirements merely to obtain a response.",
            ),
        ),
    ),
    "bedrock-throttling-quota-guide": PublicPage(
        template="public/bedrock_quota_guide.html",
        title="Bedrock Throttling and Quotas: Diagnose 429s and Add Capacity",
        description=(
            "Troubleshoot Amazon Bedrock throttling with quota checks, bounded retries and inference profiles. Evaluate TrustedRouter for approved overflow workloads."
        ),
        faq_items=(
            (
                "Does a Bedrock 429 always mean AWS has no GPUs?",
                "No. Diagnose the exact error, account quota, inference profile and traffic pattern. Throttling can reflect a limit or burst rather than a universal shortage of capacity.",
            ),
            (
                "Should I enable cross-region inference first?",
                "Evaluate it for supported models after checking permissions and processing-boundary requirements. It expands eligible AWS Regions; it is different from routing to an independent provider.",
            ),
            (
                "Can TrustedRouter bypass my AWS quotas?",
                "No. It can serve an approved workload through a separate eligible provider route. That does not change AWS account limits and depends on model compatibility and available capacity.",
            ),
        ),
    ),
    "claude-api-privacy": PublicPage(
        template="public/seo_claude_api_privacy.html",
        og_card="claude-api-privacy.png",
        title="Claude API Privacy — Through TrustedRouter",
        description=(
            "Call Anthropic Claude through a hardware-attested, open-source router. "
            "Anthropic's privacy posture plus a routing path you can verify."
        ),
    ),
    # Competitor-alternative + category SEO pages (round 2).
    "litellm-alternative": PublicPage(
        template="public/seo_litellm_alternative.html",
        og_card="litellm-alternative.png",
        title="LiteLLM Alternative — Self-Host and Verify It",
        description=(
            "Use a hosted or self-managed LiteLLM alternative with provider failover, privacy "
            "routing, OpenAI-compatible APIs, open source code, and verifiable hardware attestation."
        ),
    ),
    "portkey-alternative": PublicPage(
        template="public/seo_portkey_alternative.html",
        og_card="portkey-alternative.png",
        title="Portkey Alternative — Routing Without Logging Every Prompt",
        description=(
            "A Portkey alternative for teams that can't store prompt content. "
            "Usage metering without content logs, verifiable in source."
        ),
    ),
    "confidential-computing-llm": PublicPage(
        template="public/seo_confidential_computing_llm.html",
        og_card="confidential-computing-llm.png",
        title="Confidential Computing for LLMs — TrustedRouter",
        description=(
            "Run LLM routing through confidential computing with GCP Confidential Space, "
            "open source gateway code, remote attestation, protected TLS keys, and no prompt logs."
        ),
    ),
    "media-kit": PublicPage(
        template="public/media_kit.html",
        title="TrustedRouter Media Kit | Logos and Brand Assets",
        description=(
            "Download TrustedRouter logos, transparent PNGs, SVGs, social images, "
            "and company information for press, partners, and creators."
        ),
    ),
    "badge": PublicPage(
        template="public/confidential_ai_badge.html",
        og_card="confidential-ai-badge.png",
        og_alt=(
            "TrustedRouter Confidential AI trust seal with hardware attestation "
            "and live verification"
        ),
        title="Confidential AI Badge",
        description=(
            "A hardware-attested Confidential AI trust seal for products using "
            "TrustedRouter's strongest confidential route, with live verification."
        ),
    ),
    "tinfoil-alternative": PublicPage(
        template="public/seo_tinfoil_alternative.html",
        og_card="tinfoil-alternative.png",
        title="Tinfoil Alternative — Verifiable Privacy, Every Provider",
        description=(
            "Same verifiable-privacy bet as Tinfoil, applied as a router. "
            "Attested, no-log gateway across 100+ providers with one API."
        ),
    ),
    "sign-in-with-trustedrouter": PublicPage(
        template="public/seo_sign_in_with_trustedrouter.html",
        og_card="sign-in-with-trustedrouter.png",
        title="Sign in with TrustedRouter — Let Your Users Bring Their Own AI",
        description=(
            "Add a sign-in button and your users bring their own TrustedRouter "
            "account, fund it in the consent flow, and choose a per-app spend "
            "cap. Access [[catalog-models]] through an attested no-log gateway "
            "with the "
            "Python, TypeScript, or Swift SDK."
        ),
        faq_items=(
            (
                "Do users need to copy API keys?",
                "No. Third-party apps use TrustedRouter delegated auth so users sign in, fund their account if needed, choose the app limit, and approve access.",
            ),
            (
                "Does delegated auth expose prompt content to the app?",
                f"The app sends inference requests through the attested gateway. {CONTENT_HANDLING_CLAIM}",
            ),
        ),
    ),
    "openai-compatible-llm-api": PublicPage(
        template="public/seo_openai_compatible_llm_api.html",
        og_card="openai-compatible-llm-api.png",
        title="OpenAI-Compatible LLM API Router",
        description=(
            "Keep the OpenAI SDK. Change base_url once and call [[catalog-models]] "
            "through one API. Create a key and make the first request without a card."
        ),
        faq_items=(
            (
                "Can I keep using the OpenAI SDK?",
                "Yes. Set base_url to the TrustedRouter API and keep the usual chat completions or Responses API calls.",
            ),
            (
                "Can I still choose exact providers?",
                "Yes. Use explicit model IDs, provider filters, or TrustedRouter aliases such as trustedrouter/auto and trustedrouter/zdr.",
            ),
        ),
    ),
    "kimi-k2-api": PublicPage(
        template="public/seo_kimi_k2_api.html",
        og_card="kimi-k2-api.png",
        title="Kimi K2 API With Provider Fallback",
        description=(
            "Call Kimi K2.7 Code, Kimi K2.6, and earlier Kimi routes through an OpenAI-compatible API with "
            "multiple provider routes, structured output support, image URL normalization, and public latency data."
        ),
        faq_items=(
            (
                "Which Kimi routes can TrustedRouter use?",
                "TrustedRouter exposes the verified Kimi-serving providers in the model page and endpoint JSON, then routes by provider health and request constraints.",
            ),
            (
                "Can Kimi use public image URLs?",
                "Yes. The attested gateway downloads and normalizes supported image URLs before sending provider-compatible payloads.",
            ),
        ),
    ),
    "gemini-flash-alternative": PublicPage(
        template="public/seo_gemini_flash_alternative.html",
        og_card="gemini-flash-alternative.png",
        title="Gemini Flash Alternative Router",
        description=(
            "Compare Gemini Flash with low-cost open and proprietary alternatives "
            "using TrustedRouter pricing, provider posture, and live route measurements."
        ),
        faq_items=(
            (
                "Can I route directly to Gemini Flash?",
                "Yes. Use the Gemini model ID directly, or use an alias when you want fallback across comparable fast models.",
            ),
            (
                "How should I choose alternatives?",
                "Start with price, context length, privacy posture, and the measured latency tables on the model and leaderboard pages.",
            ),
        ),
    ),
    "ultra-low-latency-llm-api": PublicPage(
        template="public/seo_ultra_low_latency.html",
        title="Ultra-Low Latency LLM APIs Ranked by TTFT",
        description=(
            "Find the fastest LLM API routes by measured time to first token. Compare median and p95 TTFT, "
            "token prices, model intelligence and throughput by provider."
        ),
        faq_items=(
            (
                "Which LLM API has the lowest latency?",
                "The first row has the shortest median wait for a first token among qualifying routes in this sample. "
                "Check the provider as well as the model. A different host can change the wait for the same model.",
            ),
            (
                "Does a lower TTFT mean a faster answer?",
                "A short time to first token means streaming starts sooner. A route with higher effective throughput "
                "can finish a long answer earlier even if its first token arrives later.",
            ),
        ),
    ),
    "llm-provider-latency-benchmarks": PublicPage(
        template="public/seo_llm_provider_latency_benchmarks.html",
        og_card="llm-provider-latency-benchmarks.png",
        title="LLM Provider Latency Benchmarks",
        description=(
            "Compare measured time-to-first-token, throughput, uptime, and success rates "
            "across LLM providers routed continuously through TrustedRouter."
        ),
        faq_items=(
            (
                "Are these vendor claims?",
                "No. The leaderboard is generated from TrustedRouter synthetic probes and runtime metadata, not provider marketing claims.",
            ),
            (
                "Do latency probes store prompts or outputs?",
                "No. Status and leaderboard records store provider, model, latency, token, route, cost, and outcome metadata only.",
            ),
        ),
    ),
    "gift-cards": PublicPage(
        template="public/gift_cards.html",
        title="AI Gift Cards for TrustedRouter Credits",
        description=(
            "Give a friend $10, $25, $50 or $100 in TrustedRouter credits for AI models. "
            "Share one private code. No payment card is needed to redeem it."
        ),
    ),
    "pricing": PublicPage(
        template="public/pricing.html",
        og_card="pricing.png",
        title="Pricing: 5.5% Markup, No Subscription",
        description=(
            "Prepaid credits, BYOK, or usage-based billing. Pay the provider "
            "price plus 5.5%, with no monthly plan. Per-model "
            "prices are published on the models page."
        ),
    ),
    "docs": PublicPage(
        template="public/docs.html",
        og_card="docs.png",
        title="TrustedRouter API Docs: Quickstart and SDKs",
        description=(
            "Use TrustedRouter with any OpenAI-compatible SDK after one base_url change. "
            "Get quickstarts, Python and TypeScript SDKs, privacy controls, and API reference."
        ),
    ),
    "vibe-coders": PublicPage(
        template="public/claude_code.html",
        og_card="claude-code.png",
        title="Vibe Coders: Cut AI Coding Costs in 10 Seconds",
        description=(
            "Just paste one short message into a new Claude Code, Codex, or agent chat. "
            "Your agent calls DeepSeek through TrustedRouter and streams the answer "
            "into the same chat while its current setup stays exactly as it is."
        ),
        faq_items=(
            (
                "What stays in control?",
                "Claude Code, Codex, or your preferred agent remains the host with its current model, tools, permissions, project context, and settings. The pasted message asks it to make one streaming API call through TrustedRouter.",
            ),
            (
                "What happens in my agent session?",
                "Open a new agent chat, paste the message, and watch the TrustedRouter response stream into that chat. Your active model, files, settings, and workflow stay exactly as they are.",
            ),
            (
                "Which model does the quick setup use?",
                "The first message asks DeepSeek a tiny question so you can see the flow work. For later requests, tell the agent to call trustedrouter/cheap, trustedrouter/fast, trustedrouter/frontier, trustedrouter/advanced, trustedrouter/professional, trustedrouter/efficient, trustedrouter/zdr, or any named model in the catalog.",
            ),
            (
                "How should I think about savings?",
                "Savings depend on the model, prompt, output length, caching, and workload. The point is choice: routine work can use a cheaper model while difficult work can still use a frontier model. TrustedRouter records exact token and cost metadata for each request.",
            ),
            (
                "How is content handled?",
                "TrustedRouter handles prompt and output content inside the attested gateway's volatile memory for the duration of each request. Operational metadata includes model, provider, token counts, latency, cost, status, and region.",
            ),
            (
                "How can I choose when to use this flow?",
                "Start a new agent chat whenever another model fits the task. The one-time key can be revoked at any time, and the agent's original model and configuration stay constant throughout.",
            ),
        ),
    ),
    "for-developers": PublicPage(
        template="public/for_developers.html",
        title="Test [[catalog-models]] With One API",
        description=(
            "Keep your OpenAI client, change one base URL, and compare open and "
            "frontier models on your own prompts with measured pricing, automatic "
            "fallback, and privacy with proof."
        ),
        faq_items=(
            (
                "Will my existing OpenAI integration work?",
                "In most applications, yes. Keep the OpenAI SDK and request shape, replace the base URL, and use a TrustedRouter model ID. The migration guide documents the compatibility surface and the few differences by provider.",
            ),
            (
                "Which model should I try first?",
                "Use trustedrouter/auto for general routing, trustedrouter/fast when latency matters, trustedrouter/cheap when cost matters, or trustedrouter/zdr when zero data retention is required. trustedrouter/frontier, trustedrouter/advanced, trustedrouter/professional, and trustedrouter/efficient use fixed ordered pools: the first member is preferred and the rest are fallbacks, with no synthesis or implicit privacy floor. Then compare the same real prompt across routes before choosing production defaults.",
            ),
            (
                "Does TrustedRouter store prompts or outputs?",
                f"{CONTENT_HANDLING_CLAIM} Operational metadata includes model, provider, token counts, latency, cost, status, and region. Downstream provider handling remains provider specific and is published on model and provider pages.",
            ),
            (
                "What does gateway attestation prove?",
                "A fresh nonce challenge lets you verify that the live prompt gateway is running the published workload image. It does not prove the code is bug free or make every downstream provider confidential.",
            ),
        ),
    ),
    "providers/marketplace": PublicPage(
        template="public/provider_marketplace.html",
        title="TrustedRouter Provider Marketplace",
        description=(
            "Apply to list your models in the TrustedRouter marketplace. Contact "
            "provider operations, then send company, privacy, compliance, catalog, "
            "pricing, and API information in reply to our email; credentials are "
            "exchanged separately through a secure channel."
        ),
        faq_items=(
            (
                "What API format works best?",
                "An OpenAI-compatible HTTPS API is the fastest path. Include the inference base URL, authentication format, supported request types, streaming behavior, and any model-specific capability differences.",
            ),
            (
                "Why do you require model and pricing APIs?",
                "TrustedRouter refreshes provider catalogs automatically. The canonical GET /v1/models response includes availability, capabilities, pricing, and lifecycle in one document, so a separate pricing API is not required.",
            ),
            (
                "How should we provide an API key?",
                "Meet with Provider Operations first. Before approval, use the secure channel we arrange to share a dedicated, revocable key scoped to inference and model discovery. Never include a key in email or a pull request.",
            ),
            (
                "What happens after provider approval?",
                "Fork Lore-Hex/quill-router and submit one complete PR for your provider only. Pass CI and end-to-end checks. Submit full endpoint attestations and at least two independent frontier model reviews with signed TrustedRouter receipts privately. We verify the evidence before listing.",
            ),
        ),
    ),
    "apps": PublicPage(
        template="public/apps.html",
        og_card="apps.png",
        title="Apps — Built on TrustedRouter",
        description=(
            "Apps routing through TrustedRouter can self-identify and appear "
            "here. Opt-in by construction and privacy-safe: names and counts "
            "only, never prompts or keys."
        ),
    ),
    "app-rankings": PublicPage(
        template="public/encrypted_ai.html",
        og_card="apps.png",
        title="AI app rankings by token usage",
        description=(
            "Compare the most used AI apps across all privacy levels on TrustedRouter, "
            "ranked by token volume over the last 24 hours, 7 days or 30 days."
        ),
    ),
    "app-rankings/models": PublicPage(
        template="public/encrypted_ai.html",
        og_card="apps.png",
        title="Top AI models by token usage",
        description=(
            "Discover the most used AI models on TrustedRouter across all privacy levels. "
            "Compare model rankings by token volume over 24 hours, 7 days or 30 days."
        ),
    ),
    "encrypted-ai": PublicPage(
        template="public/encrypted_ai.html",
        og_card="apps.png",
        title="Encrypted AI apps by token usage",
        description=(
            "Compare AI apps by encrypted token volume on Confidential and Trusted routes "
            "over 24 hours, 7 days or 30 days. See the encrypted share for each app."
        ),
    ),
    "encrypted-ai/models": PublicPage(
        template="public/encrypted_ai.html",
        og_card="apps.png",
        title="Top AI models by encrypted token usage",
        description=(
            "Find the most used AI models on Confidential and Trusted routes. "
            "Compare encrypted token volume rankings over the last 24 hours, 7 days or 30 days."
        ),
    ),
    "token-exchange": PublicPage(
        template="public/token_exchange.html",
        title="AI Token Exchange for Enterprise",
        description=(
            "Buy AI on your terms. Compare models and providers, control your privacy "
            "requirements, and connect through one API. Download the Token Exchange buyer deck."
        ),
        og_card="token-exchange.png",
        og_alt="TrustedRouter: the AI token exchange for enterprise",
    ),
    "new-york-token-exchange": PublicPage(
        template="public/new_york_token_exchange.html",
        title="NY Token Exchange (NYTE) for Enterprise AI",
        description=(
            "Learn how the New York Token Exchange helps financial, legal, and enterprise "
            "teams compare AI models, pricing, privacy, and inference providers."
        ),
        faq_items=(
            (
                "What is the New York Token Exchange?",
                "The New York Token Exchange is a market-facing entry point for buying and "
                "supplying AI inference through TrustedRouter. Buyers compare models, pricing, "
                "privacy policies, and provider routes through one OpenAI-compatible API.",
            ),
            (
                "Does NYTE trade cryptocurrency or securities?",
                "No. AI tokens measure model inputs and outputs. NYTE offers access to model "
                "inference; it is not a cryptocurrency, securities, or financial exchange.",
            ),
            (
                "Who is NYTE built for?",
                "It is designed for financial, legal, and enterprise teams evaluating AI "
                "capacity, plus inference providers that want to present capacity, pricing, "
                "privacy evidence, and operational details to prospective buyers.",
            ),
        ),
    ),
    "token-exchange/savings": PublicPage(
        template="public/token_exchange_savings.html",
        title="Token Exchange Savings Calculator",
        description=(
            "Estimate your enterprise AI savings. Keep strategic workloads on your current "
            "provider and compare the cost of routing eligible work through the Token Exchange."
        ),
        og_card="token-exchange.png",
        og_alt="Token Exchange by TrustedRouter: compare your enterprise AI costs",
    ),
    "token-exchange/security": PublicPage(
        template="public/token_exchange_security.html",
        title="Token Exchange Security Resources",
        description=(
            "Download the TrustedRouter security deck and whitepaper for your Token Exchange "
            "review. Explore architecture, data handling, attestation and verification steps."
        ),
        og_card="token-exchange.png",
        og_alt="TrustedRouter security: attestation, data handling and verification",
    ),
    "resources": PublicPage(
        template="public/resources.html",
        title="Resources",
        description=(
            "Guides, comparisons, privacy references, API quickstarts, model benchmarks, SDKs, "
            "migration instructions, and integration pages for building with TrustedRouter."
        ),
    ),
    "customers/robot-robot-human": PublicPage(
        template="public/customer_robot_robot_human.html",
        og_card="rrh-case-study.png",
        title="Robot, Robot & Human: Production Legal AI in Three Weeks",
        description=(
            "How Robot, Robot & Human routed billions of tokens while processing "
            "170,974 litigation documents through TrustedRouter's attested gateway."
        ),
    ),
    "careers": PublicPage(
        template="public/careers.html",
        title="Work on TrustedRouter",
        description=(
            "Work on attested AI routing, open model orchestration, provider reliability, "
            "evaluations, billing, and infrastructure that developers and customers can verify."
        ),
    ),
    # Jurisdiction directories. These answer the two questions "US/EU/Chinese AI
    # models" searches conflate — which lab built the weights, and which company
    # operates the endpoint a request reaches — from the two separate catalog
    # tables that record them. Rendered by public_model_region_html, which adds
    # the per-region lists to the usual SEO page context.
    "us-ai-models": PublicPage(
        template="public/seo_us_ai_models.html",
        og_card="us-ai-models.png",
        title="US AI Models & US-Operated Providers",
        description=(
            "Find open-weight AI models from US labs and compare US-operated providers. "
            "See the Liberty shortlist and routing controls; operator country is not data residency."
        ),
        og_alt="US AI model origins and US-operated provider routes on TrustedRouter",
        faq_items=(
            (
                "What counts as a US AI model?",
                "Two different things, so TrustedRouter records them separately. A model's origin is the country of the lab that built the weights, read from that lab's own licence, terms, or regulatory filing. A route's jurisdiction is the country of the company operating the endpoint the request reaches, read from that company's own terms or filing. A model from a US lab is regularly served by providers registered outside the US, and open-weights models from other countries are regularly served by US providers, so neither fact implies the other.",
            ),
            (
                "How do I make sure my prompts only reach US providers?",
                'Set provider.jurisdiction to "us" on the request. The router then considers only providers whose recorded operator country is the United States and fails closed when none qualify, rather than falling back to a provider you did not approve. For an exact list rather than a country test, use provider.only with the provider slugs you approved.',
            ),
            (
                "Does a US provider mean my data stays in the United States?",
                "No, and this site does not claim it. The recorded country is the legal home of the company operating the endpoint, taken from its published terms, privacy policy, or regulatory filing. It says nothing about which datacentre answers a given request. Where processing location is a contractual requirement, it comes from an agreed provider allowlist and a signed agreement, not from a country code in a catalog.",
            ),
            (
                "What is the Liberty model family?",
                "Liberty is TrustedRouter's own set of panel routes: each id calls several component models and returns one answer. Every component model under every Liberty route resolves to a lab recorded as US-based in the catalog's model-origin table, and the US-AI-models page shows that as a count computed when the page renders rather than as a fixed claim. US-operated provider routes are available for each Liberty id; the default candidate pool also includes operators outside the US, so add provider.jurisdiction=\"us\" when US-operated serving is a requirement.",
            ),
        ),
    ),
    "eu-ai-models": PublicPage(
        template="public/seo_eu_ai_models.html",
        og_card="eu-ai-models.png",
        title="EU AI Models & EU-Operated Providers",
        description=(
            "Models built by EU labs, providers operated from EU member states, and why "
            "an EU-registered provider is not by itself EU data residency."
        ),
        og_alt="EU AI model origins and EU-operated provider routes on TrustedRouter",
        faq_items=(
            (
                "Which AI models are made in the EU?",
                "TrustedRouter groups catalog models by the lab that built them, using a country read from that lab's own legal notice or filing. The EU AI models page lists every lab registered in an EU member state alongside its models and the source the country came from. A vendor prefix earns an origin row once at least three of its models are in the catalog, so smaller prefixes appear on no region page rather than being assigned a country by guesswork.",
            ),
            (
                "Does the trustedrouter/eu route guarantee EU data residency?",
                "No. trustedrouter/eu is a routing preference: it narrows candidates to an EU-focused provider pool led by Mistral. Membership in that pool is based on EU-focused availability and privacy posture, and some of its providers are operated by companies registered outside the EU. For a hard requirement, set provider.only to the operators you approved, which fails closed instead of falling back, and put that allowlist in the contract.",
            ),
            (
                "Can I require an EU provider the way I can require a US one?",
                'Not with the jurisdiction preference. provider.jurisdiction accepts "us" and nothing else today, so an EU requirement is expressed with provider.only and the provider list on this page. Separately, the EU gateway region is chosen by base URL: https://api-europe-west4.quillrouter.com/v1 begins authentication, policy checks, provider selection, and streaming in Europe West inside the attested gateway.',
            ),
            (
                "Is provider jurisdiction the same as provider privacy posture?",
                "No, they are independent fields. A provider registered in an EU member state can have no recorded zero-retention or confidential-compute claim, and a provider registered elsewhere can have both. Jurisdiction is filtered with provider.only; retention and confidentiality are filtered with provider.min_privacy set to zdr or confidential.",
            ),
        ),
    ),
    "china-ai-models": PublicPage(
        template="public/seo_china_ai_models.html",
        og_card="china-ai-models.png",
        title="Chinese AI Models: Labs, Routes & Where Prompts Go",
        description=(
            "Chinese-lab models in the catalog, the providers that serve each one, and how "
            "to run those weights on a US-operated route instead of the vendor endpoint."
        ),
        og_alt="Chinese AI model origins and the operator jurisdiction of each route",
        faq_items=(
            (
                "Does using a Chinese model send my prompts to China?",
                "Only if you route it to a provider operated from China. The model's origin and the endpoint's operator are separate facts in the catalog. Most of these are open-weights models that US-registered providers also serve; a request routed to one of those reaches that provider's endpoint and is not sent on to the originating lab. A request to the vendor's own API does reach a China-registered operator, which is what the provider table on this page lists.",
            ),
            (
                "How do I use a Chinese model without China-bound traffic?",
                'Set provider.jurisdiction to "us" on the request. The router then considers only providers whose recorded operator country is the United States, and fails closed when none serve that model, rather than silently routing elsewhere. provider.only pins an exact operator allowlist when a country test is not specific enough.',
            ),
            (
                "Which providers are operated from China?",
                "The provider table on this page is generated from the catalog, listing every provider whose operator is a China-registered company according to that company's own privacy policy, terms, or regulatory filing. Some familiar Chinese AI brands are not on it: the api.z.ai and api.siliconflow.com services are operated by Singapore-registered companies under Singapore law per their own terms, so they are recorded under Singapore while the weights they serve stay grouped under the labs that built them.",
            ),
            (
                "Are Chinese models worse or less safe?",
                "That is not a question a jurisdiction directory can answer, and this page does not try to. Benchmark scores, prices, and measured latency per route are on each model page and the live leaderboard. What the catalog records is the origin country and the operator country, each with the source it was read from, so a procurement review can weigh them alongside measurements rather than instead of them.",
            ),
        ),
    ),
}

# Pool documentation stays out of PUBLIC_PAGES while feature-flagged so the
# sitemap and other listings cannot pick it up when auction_docs_visible is off.
_POOL_DOCS_PAGE = PublicPage(
    template="public/pool_docs.html",
    title="Pool: Batch Inference at Auction Prices",
    description=(
        "Send a batch with a capability grade, highest price and deadline. "
        "Pool can run it when the minute auction meets your limit, or at once "
        "with Pool Instant."
    ),
)

_POOL_PROVIDERS_PAGE = PublicPage(
    template="public/pool_providers.html",
    title="Pool for Providers: Sell Your Capacity",
    description=(
        "Sell inference capacity in Pool's minute auction. Set your lowest price "
        "and how many requests you run at once, and get paid for what you finish."
    ),
)

_POOL_RATE_CARD_GRADES: tuple[tuple[str, str], ...] = (
    ("advanced", "Advanced"),
    ("professional", "Professional"),
    ("efficient", "Efficient"),
)


def format_pool_dollars(amount: Decimal) -> str:
    """Format a positive USD amount with 4 significant figures and at least 2 decimal places."""
    if not amount.is_finite() or amount <= 0:
        raise ValueError("amount must be a finite positive Decimal")
    decimals = max(2, 3 - amount.adjusted())
    rounded = amount.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    if decimals > 2:
        new_decimals = max(2, 3 - rounded.adjusted())
        if new_decimals < decimals:
            decimals = new_decimals
            rounded = rounded.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    fixed = f"{rounded:,.{decimals}f}"
    integer_part, frac_part = fixed.split(".")
    trimmed_frac = frac_part.rstrip("0")
    if len(trimmed_frac) < 2:
        trimmed_frac = frac_part[:2]
    return f"${integer_part}.{trimmed_frac}"


def pool_rate_card_rows(quotes: Mapping[str, object]) -> list[dict[str, object]]:
    """Compute the 100%-of-index Pool rate card rows for Advanced, Professional, Efficient."""
    rows: list[dict[str, object]] = []
    for grade, label in _POOL_RATE_CARD_GRADES:
        code = GRADE_INDEX_CODES[grade]
        entry = quotes.get(code) if isinstance(quotes, Mapping) else None
        raw_value = entry.get("value") if isinstance(entry, Mapping) else None
        index_level: int | None = None
        price_at_100: int | None = None
        index_display = "not published"
        input_display = "not published"
        output_display = "not published"
        cached_display = "not published"
        if (
            not isinstance(raw_value, bool)
            and isinstance(raw_value, int | float)
            and math.isfinite(raw_value)
            and raw_value > 0
        ):
            try:
                quote_dollars = Decimal(str(raw_value))
                candidate_level = int(
                    (quote_dollars * Decimal(MICRODOLLARS_PER_DOLLAR)).to_integral_value(
                        rounding=ROUND_HALF_UP
                    )
                )
                if candidate_level > 0:
                    candidate_price = price_at(candidate_level, 10_000)
                    price_dec = Decimal(candidate_price)
                    index_level = candidate_level
                    price_at_100 = candidate_price
                    index_display = (
                        f"${int(quote_dollars):,}"
                        if quote_dollars == quote_dollars.to_integral_value()
                        else format_pool_dollars(quote_dollars)
                    )
                    input_display = format_pool_dollars(price_dec / Decimal(100_000_000))
                    output_display = format_pool_dollars(price_dec / Decimal(25_000_000))
                    cached_display = format_pool_dollars(price_dec / Decimal(1_000_000_000))
            except (InvalidOperation, ValueError, OverflowError):
                pass
        rows.append(
            {
                "grade": grade,
                "label": label,
                "code": code,
                "published": price_at_100 is not None,
                "index_level": index_level,
                "price_at_100": price_at_100,
                "index": index_display,
                "input": input_display,
                "output": output_display,
                "cached_input": cached_display,
            }
        )
    return rows


def _format_uptime(value: float | None, decimals: int = 4) -> str:
    """Render an uptime percentage. Caps display at "99.99%" — claiming
    a literal 100.0000% with a few hundred probe samples behind it is
    overconfident; "99.99%+" reads honest, matches what
    status.anthropic.com / status.github.com surface, and stops the eye
    from interpreting "100%" as a guarantee.

    Threshold is `>= 99.995` so the value rounds to 100 at 4 decimals
    of precision; anything that actually rounds below that shows its
    real number."""
    if value is None:
        return "n/a"
    if value >= 99.995:
        return ">99.99%"
    return f"{value:.{decimals}f}%"


def _seo_model_name(model: Model) -> str:
    prefix = f"{model.provider}: "
    name = model_display_name(model)
    if name.lower().startswith(prefix.lower()):
        return name[len(prefix) :]
    return name


def _hero_model_name(model: Model) -> str:
    """The name the catalog hero sentence uses: the model without its publisher.

    `_seo_model_name` only strips the prefix when it matches the stored
    publisher string; "MoonshotAI: Kimi K3" with publisher "Moonshot AI" keeps
    it. The hero sentence reads "Try Kimi K3 on us", so drop any leading
    "Publisher: " segment here. Titles and headings keep the full name.
    """
    name = _seo_model_name(model)
    return name.split(": ", 1)[1] if ": " in name else name


# The catalog hero (model, comparison and provider pages) gives one
# page-specific reason to sign up. The starter credit (STARTER_CREDIT_OFFER)
# only pays for Credits routes, so a page without one says "Bring your
# own key" and makes no credit claim. Keep the sentences free of "no", "not"
# and "never": public-page copy avoids them.
HERO_FREE_TO_START = STARTER_CREDIT_OFFER[:1].upper() + STARTER_CREDIT_OFFER[1:]
HERO_BRING_YOUR_OWN_KEY = "Bring your own key"
HERO_NOT_ON_OFFER = "Not on offer today"
_HERO_STARTER = "One key "


def _model_hero(model: Model, view: dict[str, object]) -> tuple[str, str]:
    name = _hero_model_name(model)
    if view["is_meta"]:
        candidates = cast(list[object], view["candidate_models"])
        if view["configuration_hidden"] or len(candidates) == 0:
            reach = "routes through the attested preset"
        elif orchestration_primitive(model.id) is None:
            # A pool (auto, green, zdr, ...) picks among whole models; a preset
            # composes component models.
            reach = f"picks among {len(candidates)} models"
        else:
            reach = f"routes across {len(candidates)} component models"
        return HERO_FREE_TO_START, f"Try {name} on us. {_HERO_STARTER}{reach} with automatic failover."
    routes = cast(int, view["endpoint_count"])
    if routes >= 2:
        reach = f"reaches all {routes} provider routes with automatic failover."
    elif routes == 1:
        reach = "reaches this route and every other model in the catalog."
    else:
        # The key the visitor brings is the serving provider's, which is the
        # publisher's for most models and a reseller's for a few.
        byok_providers = sorted(
            {PROVIDERS[e.provider].name for e in endpoints_for_model(model.id) if e.usage_type == "BYOK"}
        )
        key = f"{byok_providers[0]} key" if len(byok_providers) == 1 else "provider key"
        return HERO_BRING_YOUR_OWN_KEY, (
            f"Run {name} through TrustedRouter with your own {key}. "
            "One base URL, usage records and spend limits, alongside every other model in the catalog."
        )
    return HERO_FREE_TO_START, f"Try {name} on us. {_HERO_STARTER}{reach}"


_COUNT_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")


def _count_word(value: int) -> str:
    return _COUNT_WORDS[value] if 0 <= value < len(_COUNT_WORDS) else str(value)


def _short_dollars(microdollars: int, *, digits: int) -> str:
    """A per-1M price for the model page: "$0.27" in the hero (digits=2) and
    "$0.274" in the provider table (digits=3). Prices under a dime keep
    `digits` significant figures so a cheap route never reads as $0.00."""
    if microdollars <= 0:
        return "$0"
    value = Decimal(microdollars) / Decimal(MICRODOLLARS_PER_DOLLAR)
    if value >= 1:
        return f"${value:.2f}"
    if value >= Decimal("0.1"):
        return f"${value:.{digits}f}"
    text = f"{value:.{digits}g}"
    return f"${Decimal(text):f}"


def _launch_offer_lede(offer: LaunchOfferFacts) -> dict[str, object]:
    """Fortanix launch-offer hero copy, built only while the offer is live."""
    others_input, others_output = offer.others_input_microdollars, offer.others_output_microdollars
    return {
        "model_name": offer.model_name,
        "end_label": offer.end_label,
        "input": cents_label(offer.input_microdollars),
        "output": cents_label(offer.output_microdollars),
        # The sentence names one price, so it needs input and output to match.
        "lowest_claim": offer.lowest and offer.unit_price is not None,
        "unit_price": offer.unit_price,
        "others_input": None if others_input is None else _short_dollars(others_input, digits=2),
        "others_output": None if others_output is None else _short_dollars(others_output, digits=2),
    }


def _model_kind_phrase(model: Model, view: Mapping[str, object]) -> str:
    if view["is_meta"]:
        return "orchestration preset"
    if view.get("kind") == "image":
        return "image model"
    if view.get("kind") == "video":
        return "video model"
    if view["speech"]:
        return "text-to-speech model"
    if view["transcription"]:
        return "speech-to-text model"
    if view["fetch"]:
        return "web fetch tool"
    if model.supports_rerank:
        return "reranking model"
    if view["supports_embeddings"] and not view["supports_chat"]:
        return "embedding model"
    if view["supports_decide"] and not view["supports_chat"]:
        return "decision model"
    return "chat model"


def _model_page(
    settings: Settings,
    model: Model,
    view: Mapping[str, object],
    route_evidence: Mapping[str, object],
    offer: LaunchOfferFacts | None = None,
) -> dict[str, object]:
    """Presentation data for the public model page: short name, hero stats,
    provider rows with privacy badges and cost bars, the agent
    prompt, and the facts the About paragraph is built from."""
    short_name = _hero_model_name(model)
    # An orchestration's endpoint is its internal selector; the page lists
    # its component models instead of provider rows.
    endpoints = [] if view["is_meta"] else cast(list[dict[str, object]], view["endpoints"])
    # Image and video models billed per image or per second rather than per
    # token: a published media price, or no token price at all.
    listed_media_price = (
        media_price(model, [str(row["provider_slug"]) for row in endpoints])
        if view.get("kind") in ("image", "video")
        else None
    )
    media = view.get("kind") in ("image", "video") and (
        listed_media_price is not None
        or not any(
            cast(int, row["prompt_microdollars_per_million_tokens"])
            or cast(int, row["completion_microdollars_per_million_tokens"])
            for row in endpoints
        )
    )
    token_priced = not (
        media
        or view["transcription"]
        or view["fetch"]
        or (view["speech"] and not SPEECH_MODELS[model.id].token_billed)
    )
    totals = [
        cast(int, row["prompt_microdollars_per_million_tokens"])
        + cast(int, row["completion_microdollars_per_million_tokens"])
        for row in endpoints
    ]
    max_total = max(totals, default=0)
    min_total = min(totals, default=0)
    rows: list[dict[str, object]] = []
    for row, total in zip(endpoints, totals, strict=True):
        tier = cast(int, row["privacy_tier"])
        zdr = tier >= PRIVACY_TIER_ZERO_RETENTION
        cached = cast(list[int], row["cached_prompt_microdollars_per_million_tokens"])
        measured = cast(Mapping[str, object] | None, row["measured"]) or {}
        timing = route_timing(measured)
        prompt = cast(int, row["prompt_microdollars_per_million_tokens"])
        completion = cast(int, row["completion_microdollars_per_million_tokens"])
        rows.append(
            {
                "endpoint": row,
                # Every row at the lowest total, unless all rows cost the same.
                "cheapest": total == min_total and min_total != max_total,
                "zdr": zdr,
                "confidential": tier >= PRIVACY_TIER_CONFIDENTIAL,
                "trusted": tier == PRIVACY_TIER_TRUSTED,
                # No-store alone is not a ZDR commitment. Group it with Open.
                "sort_privacy": tier if zdr else PRIVACY_TIER_STANDARD,
                "input": (
                    _short_dollars(prompt, digits=3) if token_priced
                    else (media_price(model, [str(row["provider_slug"])]) or "Not published") if media
                    else row["prompt_price"]
                ),
                "output": (
                    _short_dollars(completion, digits=3) if token_priced
                    else "Included" if media
                    else row["completion_price"]
                ),
                "cached": (
                    _short_dollars(min(cached), digits=3) if cached and token_priced else "—"
                ),
                "cached_range": len(set(cached)) > 1,
                "total": _short_dollars(total, digits=2),
                "sort_price": total,
                "sort_input": prompt,
                "sort_output": completion,
                "timing": timing,
            }
        )
    # Stable sort preserves the detail view's price/name order within each tier.
    rows.sort(key=lambda row: cast(int, row["sort_privacy"]), reverse=True)
    zdr_count = sum(1 for row in rows if row["zdr"])
    confidential_names = [
        str(cast(dict[str, object], row["endpoint"])["provider"]) for row in rows if row["confidential"]
    ]
    regions = [
        label
        for label, present in (("US", view["us_provider_available"]), ("EU", view["eu_focused_provider_available"]))
        if present
    ]
    kind = _model_kind_phrase(model, view)
    lead_kind = f"open-weights {kind}" if view["open_weights"] else kind
    publisher = cast(str | None, view["provider"])
    first = f"{lead_kind[0].upper()}{lead_kind[1:]}" + (f" from {publisher}." if publisher else ".")
    route_count = len(rows)
    if view["is_meta"]:
        candidates = cast(list[object], view["candidate_models"])
        if view["configuration_hidden"] or not candidates:
            reach = "One API key routes through the attested preset, with automatic failover."
        else:
            reach = f"One API key routes across {len(candidates)} models, with automatic failover."
    elif route_count >= 2:
        reach = f"One API key reaches all {route_count} providers, with automatic failover."
    elif route_count == 1:
        route = endpoints[0]
        reach = f"{route['provider']} serves this model through TrustedRouter."
        if model.id == PEANUT_ID:
            first = "Low latency and high throughput for testing streaming clients."
            reach = "Peanut runs inside the TrustedRouter gateway, with no extra network hop."
        elif model.id == WALNUT_ID:
            first = "TinyBrainBot 53M in pure 4-bit Q4_0, for testing text chat and streaming."
            reach = "Walnut runs inside the TrustedRouter gateway without a remote provider."
        if model.id in {"stepfun-ai/step-5-preview", "stepfun/step-5-preview"}:
            reach = (
                f"{route['provider']} serves Step 5 Preview through TrustedRouter "
                f"at {route['prompt_price']} input and {route['completion_price']} output tokens."
            )
    else:
        reach = "Bring your own provider key and route it with every other model in the catalog."
    if model.id == "stepfun/step-5-preview" and route_count > 1:
        hosts = _join_phrases(list(dict.fromkeys(str(route["provider"]) for route in endpoints)))
        reach = f"Current Step 5 Preview inference providers on TrustedRouter include {hosts}."
    funded = route_count > 0 or bool(view["is_meta"] and view["prepaid"])
    llms_url = f"https://{settings.trusted_domain}/llms.txt"
    agent_prompt_lines = (
        f"Use {short_name} through TrustedRouter in this project.",
        "",
        f"1. Read {llms_url}",
        *((
            "2. Send POST requests to",
            f"   {settings.api_base_url}/rerank and read the key from",
            "   TRUSTEDROUTER_API_KEY.",
        ) if model.supports_rerank else (
            "2. Point the OpenAI-compatible client at",
            f"   {settings.api_base_url} and read the key from",
            "   TRUSTEDROUTER_API_KEY.",
        )),
    )
    return {
        "short_name": short_name,
        "sentence": f"{first} {reach}",
        "lowest_input": (
            _short_dollars(min(cast(int, r["prompt_microdollars_per_million_tokens"]) for r in endpoints), digits=2)
            if endpoints and token_priced
            else None
        ),
        "lowest_output": (
            _short_dollars(min(cast(int, r["completion_microdollars_per_million_tokens"]) for r in endpoints), digits=2)
            if endpoints and token_priced
            else None
        ),
        "price_label": (
            None
            if token_priced or not endpoints or (media and listed_media_price is None)
            else route_evidence["lowest_prompt_price"]
        ),
        "context": (
            _compact_token_count(cast(int, view["context_length_int"]))
            if cast(int, view["context_length_int"]) > 0 and not (media or view["speech"] or view["transcription"] or view["fetch"])
            else None
        ),
        "token_priced": token_priced,
        "launch_offer": _launch_offer_lede(offer) if offer is not None and token_priced else None,
        "funded": funded,
        "rows": rows,
        "provider_logos": list(
            {
                str(row["provider_slug"]): {"name": row["provider"], "logo_url": row["provider_logo_url"]}
                for row in endpoints
            }.values()
        ),
        "zdr_count": zdr_count,
        "zdr_count_word": _count_word(zdr_count),
        "confidential_names": confidential_names,
        "regions": regions,
        "kind": kind,
        "lead_kind": lead_kind,
        "agent_prompt_head": "\n".join(agent_prompt_lines),
        "agent_prompt_tail": "4. Run the tests, then show me the diff before committing.",
    }


def _comparison_hero(
    left: Model,
    right: Model,
    left_view: dict[str, object],
    right_view: dict[str, object],
) -> tuple[str, str]:
    left_name, right_name = _hero_model_name(left), _hero_model_name(right)
    left_funded = cast(int, left_view["endpoint_count"]) > 0
    right_funded = cast(int, right_view["endpoint_count"]) > 0
    switch = "Switch by changing the model name."
    if left_funded and right_funded:
        return HERO_FREE_TO_START, (
            f"Try both on us. {_HERO_STARTER}routes {left_name} and {right_name}. {switch}"
        )
    if left_funded or right_funded:
        funded, byok = (left_name, right_name) if left_funded else (right_name, left_name)
        return HERO_BRING_YOUR_OWN_KEY, (
            f"One key routes both. Your starter credit covers your first {funded} requests, "
            f"while {byok} runs on your own provider key. {switch}"
        )
    return HERO_BRING_YOUR_OWN_KEY, (
        f"Route {left_name} and {right_name} through one base URL with your own provider keys. {switch}"
    )


def _provider_hero(provider: Provider, credits_model_count: int) -> tuple[str, str]:
    if provider.slug == "trustedrouter":
        return HERO_FREE_TO_START, (
            "Try the attested gateway on us. "
            f"{_HERO_STARTER}reaches every model in the catalog."
        )
    name = provider.name
    if credits_model_count and _trusted_local_models(provider):
        return HERO_FREE_TO_START, (
            "Test streaming with Hixtube Peanut and Walnut, small text models "
            "running inside TrustedRouter's GCP gateway."
        )
    if credits_model_count >= 2:
        reach = f"reaches all {credits_model_count} {name} models, with the privacy posture shown on every route."
    elif credits_model_count == 1:
        reach = f"reaches the {name} model, with its privacy posture shown on the route."
    elif not provider.supports_byok:
        return HERO_NOT_ON_OFFER, (
            f"TrustedRouter has no {name} models on offer right now, on credits or on your own key."
        )
    else:
        return HERO_BRING_YOUR_OWN_KEY, (
            f"Bring your own {name} key and route {name} models through TrustedRouter "
            "with one base URL, usage records and spend limits."
        )
    return HERO_FREE_TO_START, f"Try {name} on us. {_HERO_STARTER}{reach}"


def _provider_hero_figures(
    provider: Provider,
    view: dict[str, object],
    served_models: list[dict[str, object]],
) -> list[tuple[str, str]]:
    """The small facts row in the provider hero. Only facts that hold for the
    provider are shown; a missing fact is left out, never shown as a "no"."""
    figures: list[tuple[str, str]] = []
    if served_models:
        figures.append(("Models", str(len(served_models))))
    prices = [
        cast(int, row["min_prompt_microdollars"])
        for row in served_models
        # A zero price is a model billed another way (per image, per second)
        # or a free route; "from $0" would misdescribe the provider.
        if row.get("min_prompt_microdollars")
    ]
    if prices:
        figures.append(("Input / 1M from", _short_dollars(min(prices), digits=2)))
    elif served_models and all(row.get("sponsored") for row in served_models):
        figures.append(("Input and output / 1M", "$0"))
    if provider.slug != "trustedrouter":
        if view.get("zero_data_retention_scope_label") == "All routes":
            figures.append(("Zero retention", "All routes"))
        if view.get("confidential_inference_verified") and not view.get("verified_route_model"):
            figures.append(("Verified", "Attested"))
    return figures


_GEMMA_CODING_PAIR = ("google/gemma-4-31b-it", "openai/gpt-oss-120b")

# Pairs whose title names both context windows instead of "Price & ...".
_CONTEXT_TITLE_PAIRS = {
    ("openai/gpt-oss-120b", "qwen/qwen3.8-27b"),
    ("qwen/qwen3.8-27b", "thinkingmachines/inkling"),
}

# Comparisons searched as a bare "X vs Y": the snippet gives both prices and
# both context windows, and the heading keeps each publisher.
_FEATURED_COMPARISON_PAIRS = _CONTEXT_TITLE_PAIRS | {
    ("nvidia/nemotron-3-ultra-550b-a55b", "nvidia/nemotron-3.5-lightning"),
    ("nvidia/nemotron-3-ultra-550b-a55b", "z-ai/glm-5.3-flash"),
    ("deepseek/deepseek-v4.1-flash", "reflection/beam-1.0"),
    ("google/gemma-4-31b-it", "openai/gpt-oss-20b"),
    ("deepseek/deepseek-v4.1-flash", "nvidia/nemotron-3.5-lightning"),
    ("deepseek/deepseek-v4-flash", "nvidia/nemotron-3-ultra-550b-a55b"),
    ("qwen/qwen3.5-122b-a10b", "tencent/hy4-preview"),
    ("deepseek/deepseek-v4.1-flash", "nvidia/nemotron-3.5-super-vl"),
    ("openai/gpt-oss-120b", "qwen/qwen-3-8-max"),
    _GEMMA_CODING_PAIR,
}


def _comparison_model_name(model: Model) -> str:
    # Use the catalog's publisher label, which can differ from the serving provider.
    # Retain established public spellings for these catalog labels.
    if model.id == "reflection/beam-1.0" and model.name == "Beam":
        return "Reflection Beam"
    if model.id == "tencent/hy4-preview" and model.name == "Tencent: Hy4 preview":
        return "Tencent Hy4 Preview"
    publisher, separator, name = model.name.partition(": ")
    # "Proxy" is a host's placeholder, not a publisher.
    if not separator or publisher == "Proxy":
        return model_display_name(model)
    if name.casefold().startswith(publisher.casefold()):
        return name
    if publisher.casefold() == "z.ai":
        publisher = "Z.AI"
    return f"{publisher} {name}"


def _snippet_name(name: str) -> str:
    """A catalog name as a search snippet quotes it.

    Runs of whitespace (double spaces, tabs, non-breaking spaces) and spaces
    at either end collapse the way the snippet collapses its text. The snippet
    keeps one space where a run was, so a name published with a trailing
    space ("UI-TARS 7B ") and formatted before ".", "," or ":" would read
    "UI-TARS 7B ." unless the name is collapsed before formatting.
    """
    return " ".join(name.split())


def _comparison_subject_name(model: Model) -> str:
    """The name a comparison summary sentence opens with, collapsed as
    `_snippet_name` does, so the snippet finds the name in the summary exactly.
    """
    return _snippet_name(_comparison_model_name(model))


def _comparison_heading_names(left: Model, right: Model) -> tuple[str, str]:
    if (left.id, right.id) not in _FEATURED_COMPARISON_PAIRS:
        return _hero_model_name(left), _hero_model_name(right)
    left_name, right_name = _comparison_model_name(left), _comparison_model_name(right)
    # "NVIDIA X vs NVIDIA Y" names the publisher once.
    publisher = left_name.removesuffix(_hero_model_name(left)).strip()
    if publisher and right_name.startswith(f"{publisher} "):
        right_name = right_name.removeprefix(f"{publisher} ")
    return left_name, right_name


def _comparison_on_credits(comparison: Mapping[str, object]) -> bool:
    """Both models have a Credits route, so one TrustedRouter key runs both on credits."""
    return bool(comparison.get("left_routes")) and bool(comparison.get("right_routes"))


def _comparison_description_tails(comparison: Mapping[str, object], *, featured: bool) -> tuple[str, ...]:
    """Tails for one pair's snippet, each stating what that pair's page shows.

    The "Side by side:" table, its More detail row's Overview link for each
    model and the model IDs in its header are on every comparison page. The
    price note only describes a cheapest route when both models have a priced
    Credits route, and one key routes both on credits only when both have a
    Credits route. A featured snippet already ends by inviting a try. Each tail
    fits the 40-character slack.
    """
    left_route, right_route = cast(
        tuple[object, object], comparison.get("priced_routes") or (None, None)
    )
    both_priced = left_route is not None and right_route is not None
    return (
        "See them side by side below.",
        *(("Prices use each model's cheapest route.",) if both_priced else ()),
        *(("Try both with one TrustedRouter key.",) if _comparison_on_credits(comparison) and not featured else ()),
        "Each model links to its overview page.",
        "Each model's API ID is in the table.",
    )


def _seo_comparison_description(left: Model, right: Model, comparison: Mapping[str, object]) -> str:
    pair = (left.id, right.id)
    first, second = (_snippet_name(name) for name in _comparison_heading_names(left, right))
    # Name only what the table compares: a price row needs a price for both
    # models, and speed needs both timed.
    shown = (
        *(("price",) if comparison.get("shows_price") else ()),
        *(("speed",) if comparison.get("both_timed") else ()),
        "context",
    )
    compared = f"{', '.join(shown)}, and privacy" if len(shown) > 1 else "context and privacy"
    # Names too long for any wording are left out whole, never cut.
    nameless = f"Compare {compared} for these two models on TrustedRouter."
    if pair not in _FEATURED_COMPARISON_PAIRS:
        sentences = [
            text
            for sentence in cast(Sequence[str], comparison["summary_sentences"])
            if (text := " ".join(sentence.split()))
        ]
        lead = " ".join(sentences)
        # Too long: keep the first sentence, so the snippet is not cut off with
        # "...". The summary comes as separate sentences, so no sentence end is
        # looked for inside a name such as "Dr. Llama 70B".
        first_sentence = sentences[0] if sentences else ""
        # Too thin: name both models.
        named = f"Compare {compared} for {first} and {second}"
        # One sentence listing several advantages can fill the snippet alone,
        # without its "(1,048,576 vs 262,144 tokens)" detail, or down to its
        # first advantage, before any cut. Both edits look only past the model
        # name the sentence opens with, so a name such as "Kimi-K3.1-Pro (US)"
        # or "Qvx has Eyes and Ears" is never edited. The summary writes each
        # name as `_comparison_subject_name` gives it, whitespace already
        # collapsed as above, so the match is exact. A sentence that opens with
        # neither name (a note such as "Each model is served by one provider.")
        # is left as it is.
        subjects = sorted(
            {_comparison_subject_name(left), _comparison_subject_name(right)} - {""}, key=len, reverse=True,
        )
        subject = next((name for name in subjects if first_sentence.startswith(f"{name} has ")), None)
        if subject is None:
            compact = first_claim = first_sentence
        else:
            claims = re.sub(r" \([\d,]+ vs [\d,]+ tokens\)", "", first_sentence.removeprefix(subject))
            compact = f"{subject}{claims}"
            first_claim = subject + re.sub(r"^( has .+?)(?:, | and ).*$", r"\1.", claims)
        naming_both = (
            f"{lead} {named} on TrustedRouter.",
            f"{first_sentence} {named} on TrustedRouter.",
            *(
                f"{claim} {both}"
                for claim in (lead, first_sentence, compact, first_claim)
                for both in (f"{named}.", f"Compare {first} and {second}.")
            ),
        )
        naming_one = (
            f"{lead} Compare {compared}.",
            f"{first_sentence} Compare {compared}.",
            lead,
            first_sentence,
            compact,
            f"{first_claim} Compare {compared}.",
        )
        # A wording that names both models wins whenever one fits, even padded
        # with tails; one that names a single model is for names too long to fit.
        # With no summary there is no such wording: a bare "Compare context and
        # privacy." would leave the tails' "them" with nothing to point at.
        fits = any(len(" ".join(wording.split())) <= SEO_DESCRIPTION_MAX_LENGTH for wording in naming_both)
        return fit_seo_description(
            naming_both if fits else naming_one if lead else nameless,
            *_comparison_description_tails(comparison, featured=False),
            fallback=nameless,
        )

    # Searchers type the bare "X vs Y": answer with both prices and both
    # context windows, then one reason to try them here.
    facts = []
    left_price, right_price = comparison.get("left_price"), comparison.get("right_price")
    if left_price is not None and right_price is not None:
        facts.append(f"1M in + 1M out: {first} from {left_price}, {second} from {right_price}.")
    if left.context_length and right.context_length:
        left_window, right_window = _compare_tokens(left.context_length), _compare_tokens(right.context_length)
        label = "Context" if facts else f"{first} vs {second} context"
        facts.append(
            f"{label}: both fit {left_window} tokens." if left_window == right_window
            else f"{label}: {left_window} vs {right_window} tokens."
        )
    tails = _comparison_description_tails(comparison, featured=True)
    # One key runs both on credits only when both models have a Credits route.
    on_credits = _comparison_on_credits(comparison)
    if not facts:
        invite = " Try both with one API key." if on_credits else ""
        return fit_seo_description(f"{first} vs {second} on TrustedRouter.{invite}", *tails, fallback=nameless)
    short_hook = "Try both on TrustedRouter."
    hook = (
        short_hook if not on_credits
        else "Test both on your code with one TrustedRouter key." if pair == _GEMMA_CODING_PAIR
        else "Try both with one TrustedRouter key."
    )
    # Long names drop the hook's detail, then the second fact, before any cut.
    return fit_seo_description(
        (" ".join((*facts, hook)), " ".join((*facts, short_hook)), f"{facts[0]} {short_hook}"),
        *tails,
        fallback=nameless,
    )


def _seo_comparison_title(left: Model, right: Model, comparison: Mapping[str, object]) -> str:
    left_name, right_name = _comparison_heading_names(left, right)
    base = " ".join(f"{left_name} vs {right_name}".split())
    if (left.id, right.id) in _CONTEXT_TITLE_PAIRS and left.context_length and right.context_length:
        left_limit, right_limit = _compare_tokens(left.context_length), _compare_tokens(right.context_length)
        for title in (f"{base}: {left_limit} vs {right_limit} context", f"{base}: {left_limit}/{right_limit} context"):
            if len(title) <= SEO_TITLE_MAX_LENGTH:
                return title
    # Promise speed only when both models have measurements.
    suffixes = (
        (": Price, Speed & Context", ": Price & Speed") if comparison.get("both_timed") else (": Price & Context",)
    ) + (" Pricing",)
    for suffix in suffixes:
        if len(f"{base}{suffix}") <= SEO_TITLE_MAX_LENGTH:
            return f"{base}{suffix}"
    # Model versions and sizes distinguish the query intent. Drop boilerplate
    # before names; the search engine can choose its own display truncation.
    return base


@lru_cache(maxsize=1)
def _env() -> Environment:
    # Lazy import: trusted_router.homepage imports this module at call time.
    from trusted_router.homepage import (
        fill_catalog_claim,
        live_model_count,
        public_catalog_claim,
        publisher_icons,
    )

    env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        autoescape=select_autoescape(["html"]),
        keep_trailing_newline=True,
        # Page data carries a placeholder for the catalog claim; every
        # rendered expression passes through here, so one swap covers titles,
        # descriptions, FAQ answers and JSON-LD.
        finalize=fill_catalog_claim,
    )
    env.filters["uptime_pct"] = _format_uptime
    # Fill before measuring: the length limits apply to the claim, not the placeholder.
    env.filters["seo_title"] = lambda value: seo_title(fill_catalog_claim(value))
    env.filters["provider_link_rel"] = provider_link_rel
    env.filters["seo_meta_description"] = lambda value: seo_meta_description(fill_catalog_claim(value))
    env.globals["provider_logo_url"] = provider_logo_url
    env.globals["model_display_name"] = model_display_name
    env.globals["epoch_eci"] = epoch_eci
    env.globals["provider_page_slug"] = provider_page_slug
    env.globals["page_header_icon"] = page_header_icon
    env.globals["page_header_short_line"] = page_header_short_line
    env.globals["page_header_title_size"] = page_header_title_size
    env.globals["page_header_short_title"] = page_header_short_title
    env.globals["fortanix_launch_offer"] = fortanix_launch_offer
    env.globals["launch_offer_facts"] = launch_offer_facts
    env.globals["decide_url"] = decide_url
    env.globals["decide_path"] = DECIDE_PATH
    env.globals["decide_path_aliases"] = DECIDE_PATH_ALIASES
    env.globals["content_handling_claim"] = CONTENT_HANDLING_CLAIM
    env.globals["gateway_processing_claim"] = gateway_processing_claim
    env.globals["gateway_hop_claim"] = GATEWAY_HOP_CLAIM
    env.globals["vendor_exclusion_claim"] = VENDOR_EXCLUSION_CLAIM
    env.globals["starter_credit_offer"] = STARTER_CREDIT_OFFER
    from trusted_router.routes.oauth_keys import (
        AGENT_LOAD_KEY_COMMAND,
        AGENT_SIGNUP_COMMAND,
        AGENT_STARTER_MODEL,
    )

    env.globals["agent_signup_command"] = AGENT_SIGNUP_COMMAND
    env.globals["agent_load_key_command"] = AGENT_LOAD_KEY_COMMAND
    env.globals["agent_starter_model"] = AGENT_STARTER_MODEL
    # Callable, not a value: this env is lru_cached and shared across
    # requests, so it must read the per-request ContextVar at render time.
    env.globals["csp_nonce"] = current_csp_nonce
    # Shared header: live catalog size and lab icons for the model search.
    env.globals["live_model_count"] = live_model_count
    env.globals["public_catalog_claim"] = public_catalog_claim
    env.globals["publisher_icons"] = publisher_icons
    from trusted_router.brand_theme import brand_og_alt, brand_og_image, brand_theme

    env.globals["brand_theme"] = brand_theme
    env.filters["brand_og"] = brand_og_image
    env.filters["brand_og_alt"] = brand_og_alt
    return env


def _static_version(settings: Settings) -> str:
    # In production this is the release tag (cache-friendly across requests).
    # In dev, fall back to the latest mtime of the static dir so every edit
    # invalidates the browser cache without a hard-reload.
    if settings.release and settings.release != "local":
        return settings.release
    static_dir = Path(__file__).parent / "static"
    try:
        mtime = max(p.stat().st_mtime for p in static_dir.iterdir() if p.is_file())
        return f"local-{int(mtime)}"
    except (OSError, ValueError):
        return "local"


def dashboard_html(
    settings: Settings,
    *,
    api_base_url: str | None = None,
    brand_name: str = "TrustedRouter",
    site_url: str | None = None,
    show_newest_models: bool = True,
    show_skyline: bool = False,
) -> str:
    domain = settings.trusted_domain
    resolved_api_base_url = api_base_url or settings.api_base_url
    environment = settings.environment.lower()
    canonical_site_url = canonical_public_url(settings)
    site_url = site_url or canonical_site_url
    alternate_brand = brand_name != "TrustedRouter"
    tr_config = {
        "environment": environment,
        "defaultDevUser": "" if environment not in {"local", "test"} else DEV_USER_FALLBACK,
        "apiBaseUrl": resolved_api_base_url,
        "stablecoinCheckoutEnabled": settings.stablecoin_checkout_enabled,
        "paypalEnabled": settings.paypal_enabled,
        "googleEnabled": settings.google_oauth_enabled,
        "githubEnabled": settings.github_oauth_enabled,
    }
    from trusted_router.homepage import homepage_context

    return (
        _env()
        .get_template("homepage/index.html")
        .render(
            **homepage_context(
                resolved_api_base_url, show_newest_models=show_newest_models, show_skyline=show_skyline,
            ),
            # Local previews (tunnels) stay out of search; test renders like production.
            homepage_noindex=environment == "local",
            organization_json_ld=_json_ld_graph(settings),
            api_base_url=resolved_api_base_url,
            site_url=site_url,
            canonical_site_url=canonical_site_url,
            brand_name=brand_name,
            alternate_brand=alternate_brand,
            og_image=f"https://{domain}/static/homepage/social-card-v2.jpg",
            tr_config=json.dumps(tr_config),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            paypal_enabled=settings.paypal_enabled,
            primary_region=settings.primary_region,
            static_version=_static_version(settings),
            agent_login_public=settings.agent_login_public,
        )
    )


def public_apps_html(settings: Settings, *, apps: dict[str, object]) -> str:
    """Render the /apps directory page with the cached app-usage snapshot.
    Reuses the PUBLIC_PAGES["apps"] metadata (title/description/OG) and injects
    the privacy-safe ranked app list (see trusted_router.apps.aggregate_apps)."""
    page = PUBLIC_PAGES["apps"]
    return (
        _env()
        .get_template(page.template)
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/apps",
            title=f"{page.title} | TrustedRouter",
            heading=page.title,
            description=page.description,
            og_image=_og_image_url(settings, page.og_card),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
            apps=apps,
            app_profiles=sorted(app_directory().profiles.values(), key=lambda item: item.name.casefold()),
        )
    )


def public_encrypted_ai_html(settings: Settings, *, view: dict[str, object]) -> str:
    """Only the four ranking pages are canonical, not date or category filters."""
    slug = str(view["base_path"]).lstrip("/") + ("/models" if view["models_only"] else "")
    return _render_public_page(settings, PUBLIC_PAGES[slug], path=f"/{slug}", extra_context={"view": view})


def public_app_profile_html(
    settings: Settings, profile: Listing, snapshot: Mapping[str, Any] | None,
) -> str:
    view = app_profile_view(profile, snapshot)
    description = profile.description
    if len(description) < 120:
        description += f" View the {profile.name} app profile and privacy information on TrustedRouter."
    path = f"/apps/{profile.slug}"
    return _render_public_page(
        settings,
        PublicPage(
            template="public/app_profile.html", title=f"{profile.name} AI app profile",
            description=seo_meta_description(description), og_card="apps.png",
        ),
        path=path,
        extra_context={"view": view},
        extra_json_ld=({
            "@type": "SoftwareApplication", "name": profile.name,
            "applicationCategory": view["category"], "description": profile.description,
            "url": canonical_public_url(settings, path),
        },),
    )


def _og_image_url(settings: Settings, og_card: str | None) -> str:
    """Resolve the social-card URL for a page. Returns the tailored card
    only when its PNG exists under static/og/; otherwise the default
    brand card. Lets us declare per-page cards before the images are
    generated without ever serving a 404 unfurl."""
    if og_card and (STATIC_DIR / "og" / og_card).is_file():
        return f"https://{settings.trusted_domain}/static/og/{og_card}"
    return f"https://{settings.trusted_domain}/og.png"


_IMG_SRC_RE = re.compile(r'<img\b[^>]*?\bsrc=["\']([^"\']+)["\']', re.IGNORECASE)
_SVG_RE = re.compile(r"<svg\b", re.IGNORECASE)


def _first_body_image(body_html: str) -> tuple[str, str] | None:
    """First image-like element in document order: ('img', src) or ('svg', '')."""
    img = _IMG_SRC_RE.search(body_html)
    svg = _SVG_RE.search(body_html)
    if img and (not svg or img.start() < svg.start()):
        return ("img", img.group(1))
    if svg:
        return ("svg", "")
    return None


def _absolute_url(settings: Settings, url: str) -> str:
    if url.startswith(("http://", "https://")):
        return url
    return f"https://{settings.trusted_domain}/{url.lstrip('/')}"


def _blog_og_image(settings: Settings, post: BlogPost) -> str:
    """Social card for a blog post: explicit override, else the post's first
    embedded image (an <img> src, or the rasterized PNG of the first inline
    <svg> at static/og/blog/<slug>.png), else the default brand card."""
    if post.og_image:
        return _absolute_url(settings, post.og_image)
    first = _first_body_image(post.body_html)
    if first and first[0] == "img":
        return _absolute_url(settings, first[1])
    if first and first[0] == "svg":
        card = STATIC_DIR / "og" / "blog" / f"{post.slug}.png"
        if card.is_file():
            return f"https://{settings.trusted_domain}/static/og/blog/{post.slug}.png"
    return f"https://{settings.trusted_domain}/og.png"


def _newest_first(posts: Iterable[BlogPost]) -> list[BlogPost]:
    """Reverse-chronological, enforced here rather than trusted upstream.

    BLOG_POSTS is a hand-maintained tuple and had drifted: the-models-that-say-no
    (2026-06-16) sat above a 2026-06-17 post. Sorting at render time makes the
    order a property of the code instead of a thing every future author has to
    remember, and `published_date` is ISO so the string compare is the date
    compare.
    """
    return sorted(posts, key=lambda post: post.published_date, reverse=True)


def _blog_index_posts(settings: Settings) -> tuple[BlogIndexPost, ...]:
    return tuple(
        BlogIndexPost(post=post, image=_blog_og_image(settings, post))
        for post in _newest_first(published_posts())
    )


def _featured_blog_posts(settings: Settings) -> tuple[BlogIndexPost, ...]:
    """The featured posts, newest first.

    FEATURED_SLUGS chooses WHICH posts are featured; it does not choose their
    order. Both sections on this page read newest-first, so a reader does not
    have to work out that one of them follows a different rule.

    A slug that matches no post is skipped here and fails a test instead. The
    blog index should not 500 because somebody renamed a post, but it also
    should not silently show one card where two were intended.
    """
    featured = [post for slug in FEATURED_SLUGS if (post := published_post(slug)) is not None]
    return tuple(
        BlogIndexPost(post=post, image=_blog_og_image(settings, post))
        for post in _newest_first(featured)
    )


def _json_ld_graph(settings: Settings, *nodes: dict[str, object] | None) -> str:
    """Every page's graph, with the operating company always in it.

    The Organization node is prepended here rather than added at each call
    site. There are a dozen of those and adding it to each would be a dozen
    places to forget it, which matters because an assistant asked "who runs
    this and how do I contact them" has no reason to have landed on whichever
    page somebody remembered to annotate.
    """
    graph = [node for node in nodes if node]
    if len(graph) == 1:
        payload: dict[str, object] = {"@context": "https://schema.org", **graph[0]}
    else:
        graph = [_organization_node(settings), *graph]
    payload = {"@context": "https://schema.org", "@graph": graph}
    # The HTML parser recognizes an end tag even inside a JSON string.
    return json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c")


def _breadcrumb_node(settings: Settings, crumbs: Sequence[tuple[str, str]]) -> dict[str, object]:
    return {
        "@type": "BreadcrumbList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": index,
                "name": label,
                "item": f"https://{settings.trusted_domain}{path}",
            }
            for index, (label, path) in enumerate(crumbs, start=1)
        ],
    }


def _faq_node(faq_items: Sequence[tuple[str, str]]) -> dict[str, object] | None:
    if not faq_items:
        return None
    return {
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": question,
                "acceptedAnswer": {"@type": "Answer", "text": answer},
            }
            for question, answer in faq_items
        ],
    }


def _blog_index_json_ld(settings: Settings) -> str:
    return _json_ld_graph(
        settings,
        _breadcrumb_node(settings, (("Home", "/"), ("Blog", "/blog"))),
        {
            "@type": "Blog",
            "name": "TrustedRouter Blog",
            "url": f"https://{settings.trusted_domain}/blog",
            "blogPost": [
                {
                    "@type": "BlogPosting",
                    "headline": post.title,
                    "url": f"https://{settings.trusted_domain}{post.href}",
                    "datePublished": post.published_date,
                    "description": post.description,
                }
                for post in published_posts()
            ],
        },
    )


def _blog_post_json_ld(settings: Settings, post: BlogPost) -> str:
    return _json_ld_graph(
        settings,
        _breadcrumb_node(
            settings,
            (("Home", "/"), ("Blog", "/blog"), (post.title, post.href)),
        ),
        {
            "@type": "BlogPosting",
            "headline": post.title,
            "description": post.description,
            "datePublished": post.published_date,
            "dateModified": post.published_date,
            "url": f"https://{settings.trusted_domain}{post.href}",
            "image": _blog_og_image(settings, post),
            "author": {"@type": "Person", "name": "Joseph Perla"},
            "publisher": {
                "@type": "Organization",
                "name": "TrustedRouter",
                "url": f"https://{settings.trusted_domain}/",
            },
            "isBasedOn": post.source_url,
        },
    )


def _organization_node(settings: Settings) -> dict[str, object]:
    """The operating company, in the form a verifier can actually check.

    Every Organization node on the site until now was a two-field publisher
    stub -- name and url -- attached to a blog post or a dataset. None of them
    said who operates TrustedRouter, how to reach a human, or where the company
    is, which is exactly what an assistant is asked when somebody wants to know
    whether a vendor is real before sending it traffic.

    The values come from the same settings the legal and procurement pages
    render, so this cannot drift into being a second, prettier set of facts.
    contactPoint is split by purpose because "who do I email about a
    vulnerability" and "who do I email about an invoice" are different
    questions with different answers.
    """
    from trusted_router.homepage import public_catalog_claim

    domain = settings.trusted_domain
    return {
        "@type": "Organization",
        "@id": f"https://{domain}/#organization",
        "name": "TrustedRouter",
        "legalName": settings.legal_entity_name,
        "url": f"https://{domain}/",
        "mainEntityOfPage": f"https://{domain}/about",
        # apple-touch-icon.png, not logo.png: the latter was asserted without
        # being checked and 404s in production, and a logo a consumer cannot
        # fetch is worse than omitting the field -- it is a broken claim inside
        # the node that exists to establish this company is real. 180x180 PNG.
        "logo": _absolute_url(settings, "/static/apple-touch-icon.png"),
        # EIN and DUNS are already published on /legal for procurement. Repeating
        # them here in the machine-readable node is the difference between a
        # human being able to verify the company and an assistant being able to.
        "taxID": settings.legal_entity_ein,
        "duns": settings.legal_entity_duns,
        "description": (
            "An OpenAI-compatible AI router with an attested prompt path: one API "
            f"for {public_catalog_claim()} across many providers, with provider fallback, "
            "zero-retention routing, and a gateway whose running source commit and "
            "image digest can be verified."
        ),
        "address": {
            "@type": "PostalAddress",
            "streetAddress": settings.legal_entity_street,
            "addressLocality": settings.legal_entity_city,
            "addressRegion": settings.legal_entity_region,
            "postalCode": settings.legal_entity_postal_code,
            "addressCountry": settings.legal_entity_country,
        },
        "contactPoint": [
            {
                "@type": "ContactPoint",
                "contactType": "customer support",
                "telephone": settings.legal_entity_phone,
                "url": f"https://{domain}/support",
                "availableLanguage": ["en"],
            },
            {
                "@type": "ContactPoint",
                "contactType": "security",
                "email": settings.security_contact_email,
                "url": f"https://{domain}/security",
                "availableLanguage": ["en"],
            },
            {
                "@type": "ContactPoint",
                "contactType": "sales",
                "telephone": settings.legal_entity_phone,
                "url": f"https://{domain}/contact",
                "availableLanguage": ["en"],
            },
        ],
        # Profiles that identify this organization somewhere OTHER than this
        # site, so a search engine or agent can disambiguate "TrustedRouter"
        # from similarly named entities. Only add a URL that actually resolves
        # to a profile we own: a sameAs pointing at a page that does not exist
        # is a broken identity claim, which is worse for disambiguation than
        # publishing nothing. There is no Wikipedia article and no Wikidata
        # entity as of 2026-08-24 (checked: article 404s, wbsearchentities
        # returns zero results) — add the Wikidata URI here once one exists.
        "sameAs": [
            "https://github.com/Lore-Hex",
            # Verified the page title "NY Token Exchange | LinkedIn" on 2026-12-12.
            "https://www.linkedin.com/company/nytokenexchange",
            "https://x.com/trustedrouter",
            f"https://{domain}/trust",
        ],
    }


def _dataset_node(
    *,
    name: str,
    description: str,
    url: str,
    keywords: Sequence[str] = (),
) -> dict[str, object]:
    return {
        "@type": "Dataset",
        "name": name,
        "description": description,
        "url": url,
        "creator": {
            "@type": "Organization",
            "name": "TrustedRouter",
            "url": "https://trustedrouter.com/",
        },
        "license": "https://www.apache.org/licenses/LICENSE-2.0",
        "keywords": list(keywords),
        "measurementTechnique": "Synthetic streaming probes and metadata-only route telemetry",
    }


def _item_list_node(
    *,
    name: str,
    items: Sequence[dict[str, object]],
    include_count: bool = True,
) -> dict[str, object]:
    return {
        "@type": "ItemList",
        "name": name,
        **({"numberOfItems": len(items)} if include_count else {}),
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": index,
                "url": str(item["url"]),
                "name": str(item["name"]),
            }
            for index, item in enumerate(items, start=1)
        ],
    }


def _catalog_evidence_item_list_node(
    settings: Settings,
    evidence: Mapping[str, object] | None,
) -> dict[str, object] | None:
    if evidence is None:
        return None
    raw_models = evidence.get("models")
    if not isinstance(raw_models, list):
        return None
    items: list[dict[str, object]] = []
    for raw_model in raw_models:
        if not isinstance(raw_model, Mapping):
            continue
        name = raw_model.get("name")
        href = raw_model.get("detail_href")
        if isinstance(name, str) and isinstance(href, str):
            items.append(
                {
                    "name": name,
                    "url": f"https://{settings.trusted_domain}{href}",
                }
            )
    if not items:
        return None
    return _item_list_node(name="Featured TrustedRouter model routes", items=items)


def _provider_page_node(settings: Settings, provider: Provider) -> dict[str, object]:
    page_url = f"https://{settings.trusted_domain}/providers/{provider_page_slug(provider.slug)}"
    organization: dict[str, object] = {
        "@type": "Organization",
        "name": provider.name,
        "logo": _absolute_url(settings, provider_logo_url(provider.slug)),
    }
    homepage_url = provider_homepage_url(provider.slug)
    if homepage_url:
        organization["url"] = homepage_url
    return {
        "@type": "WebPage",
        "name": f"{provider.name} models on TrustedRouter",
        "url": page_url,
        "about": organization,
    }


# Pages that take a reader through connecting one app. They close with a link
# to star the repository, after the setup steps and the questions.
SETUP_GUIDE_PAGES = frozenset({
    "docs/agent-setup",
    "docs/agentrun",
    "docs/capy",
    "docs/claude-code",
    "docs/claude-desktop",
    "docs/cline",
    "docs/coder",
    "docs/deepseek-harness",
    "docs/freefall",
    "docs/gomodel",
    "docs/herdr",
    "docs/omnara",
    "docs/open-multi-agent",
    "docs/opencode",
    "docs/opencode-deepseek",
    "docs/paperclip",
    "docs/sonarqube",
    "docs/strix",
    "docs/term-llm",
})


def public_page_html(
    settings: Settings,
    page_key: str,
    *,
    site_url: str | None = None,
    canonical_path: str | None = None,
    robots_meta: str | None = None,
) -> str:
    page = PUBLIC_PAGES[page_key]
    path = f"/{page_key}"
    free_api = _free_llm_api_context() if page_key == "free-llm-api" else None
    if free_api is not None and free_api["free_api_floor"]:
        page = _free_llm_api_page(page, free_api["free_api_floor"])
    return _render_public_page(
        settings,
        page,
        path=path,
        page_key=page_key,
        site_url=site_url,
        canonical_url_override=(
            canonical_public_url(settings, canonical_path) if canonical_path is not None else None
        ),
        robots_meta=robots_meta,
        extra_json_ld=(
            {
                "@type": "WebPage",
                "name": page.title,
                "url": canonical_public_url(settings, canonical_path or path),
                "description": page.description,
            },
        ) if page_key == "llm-gateway-pricing" else (),
        extra_context=(
            (opencode_context() | gateway_cost_context())
            if page_key in {"docs/opencode", "docs/opencode-deepseek", "docs/deepseek-harness"}
            else opencode_context() if page_key in {"coding-agent-api-keys", "docs/agentrun"}
            else claude_code_context() if page_key == "docs/claude-code"
            else gateway_cost_context()
            if page_key in {"llm-gateway-pricing", "docs/cut-llm-api-costs"}
            else decide_page_context() if page_key == "docs/decide"
            else {"pool_docs_visible": settings.auction_docs_visible} if page_key == "docs/batch"
            else {"agent_login_public": settings.agent_login_public} if page_key == "docs/agent-setup"
            else _green_tokens_context() if page_key == "green-tokens"
            else {"quote": _digitalocean_chat_quote()} if page_key == "digitalocean-vs-openrouter"
            else _latency_ranking(settings) if page_key == "ultra-low-latency-llm-api"
            else {"performance_hrefs": _performance_hrefs(settings)}
            if page_key in {
                "choose", "uncensored-ai-models", "llm-provider-latency-benchmarks",
                "kimi-k2-api", "gemini-flash-alternative",
            }
            else token_index_context() if page_key == "index"
            else company_signin_context(page_key) if page_key in COMPANY_SIGNIN_PAGES
            else {"hero_price_bars": _popular_price_bars(test_mode=settings.environment == "test"),
                  "asr_chart": transcription_chart()}
            if page_key == "pricing"
            else {"products": gift_products(settings), "sales": settings.gift_card_sales_enabled}
            if page_key == "gift-cards"
            else free_api if free_api is not None
            else None
        ),
    )


def _pool_index_context() -> dict[str, Any]:
    as_of = (
        _token_index.AS_OF
        if isinstance(_token_index.AS_OF, str) and _token_index.AS_OF.strip()
        else None
    )
    quotes = _token_index.QUOTES if isinstance(_token_index.QUOTES, Mapping) else {}
    return {
        "pool_index_as_of": as_of,
        "pool_rate_card": pool_rate_card_rows(quotes),
    }


def pool_docs_html(settings: Settings) -> str:
    return _render_public_page(
        settings,
        _POOL_DOCS_PAGE,
        path="/docs/pool",
        extra_context=_pool_index_context(),
    )


def pool_providers_html(settings: Settings) -> str:
    fee_bps = settings.auction_fee_bps
    return _render_public_page(
        settings,
        _POOL_PROVIDERS_PAGE,
        path="/docs/pool/providers",
        extra_context={
            **_pool_index_context(),
            "pool_fee": _format_bps_percent(fee_bps),
            "pool_provider_share": _format_bps_percent(10_000 - fee_bps),
        },
    )


def _format_bps_percent(bps: int) -> str:
    """Render basis points as a percentage without trailing zeros (``550`` is ``5.5%``)."""
    whole, hundredths = divmod(bps, 100)
    return f"{whole}.{hundredths:02d}".rstrip("0").rstrip(".") + "%"


def _cents_per_million(microdollars_per_million: int) -> str:
    """Price per million tokens in cents, the way the 1¢ floor is quoted."""
    cents = Decimal(microdollars_per_million) / Decimal(MICRODOLLARS_PER_DOLLAR // 100)
    if cents >= 100:
        return f"${cents / 100:.2f}"
    rounded = cents.quantize(Decimal("1")) if cents >= 10 else cents.quantize(Decimal("0.1"))
    return f"{rounded.normalize():f}¢"


def _free_llm_api_context() -> dict[str, Any]:
    """The price table plus its lowest per-token price, so the header, meta
    description and FAQ quote the same live number as the table."""
    models = free_llm_api_models()
    floor = min((model["floor_micro"] for model in models), default=None)
    return {
        "free_api_models": models,
        "free_api_floor": _cents_per_million(floor) if floor is not None else None,
    }


def _free_llm_api_page(page: PublicPage, floor: str) -> PublicPage:
    faq = dict(page.faq_items)
    faq["Is the LLM API free?"] = (
        f"Eligible new accounts start with {STARTER_CREDIT_OFFER}, with no card. After that, the cheapest "
        f"models cost {floor} per million tokens, so small projects cost very little."
    )
    lead = (
        f"Get a free LLM API key and {STARTER_CREDIT_OFFER}. No card required. "
        f"After that, models start at {floor} per million tokens"
    )
    return replace(
        page,
        description=fit_seo_description((f"{lead} through one OpenAI-compatible API.", f"{lead}.")),
        faq_items=tuple(faq.items()),
    )


def free_llm_api_models(limit: int = 6) -> list[dict[str, Any]]:
    """The trustedrouter/cheap pool, cheapest first, priced from the live catalog."""
    offer_label = LaunchOfferFacts.end_label if fortanix_launch_offer() else None
    rows: list[tuple[int, dict[str, Any]]] = []
    for model in cheap_candidate_models():
        if model.internal_only:
            continue
        route = _cheapest_priced_route(model)
        if route is None:
            continue
        prompt = route.prompt_price_microdollars_per_million_tokens
        completion = route.completion_price_microdollars_per_million_tokens
        rows.append((prompt + completion, {
            "id": model.id,
            "input": _cents_per_million(prompt),
            "output": _cents_per_million(completion),
            "offer": offer_label if model.id == LAUNCH_OFFER_MODEL_ID else None,
            "floor_micro": min(prompt, completion),
        }))
    rows.sort(key=lambda row: (row[0], row[1]["id"]))
    return [row for _, row in rows[:limit]]


def _green_tokens_context() -> dict[str, Any]:
    from trusted_router.catalog_energy import GREEN_MODEL_ID, renewable_provider_slugs

    return {"green_models": [
        {"id": candidate.id, "name": model_display_name(candidate), "provider": endpoint.provider}
        for candidate in meta_candidate_models(GREEN_MODEL_ID)
        for endpoint in endpoints_for_model(candidate.id)
        if endpoint.usage_type == "Credits" and endpoint.provider in renewable_provider_slugs()
    ]}


def public_openrouter_notice_html() -> str:
    return _env().get_template("public/openrouter_notice.html").render()


def public_openrouter_experiment_html(settings: Settings, variant_slug: str) -> str:
    variant = OPENROUTER_PAID_LANDING_VARIANTS[variant_slug]
    path = f"/openrouter-alternative/lp/{variant.slug}"
    page = PublicPage(
        template="public/experiment_openrouter_variant.html",
        title=variant.title,
        description=variant.description,
    )
    return _render_public_page(
        settings,
        page,
        path=path,
        site_url=canonical_public_url(settings, path),
        canonical_url_override=canonical_public_url(
            settings,
            "/openrouter-alternative",
        ),
        robots_meta="noindex,follow",
        extra_context={"variant": variant},
    )


def public_google_search_experiment_html(
    settings: Settings,
    cell: GoogleSearchExperimentCell,
) -> str:
    path = f"/openrouter-alternative/test/{cell.cell_id}"
    page = PublicPage(
        template="public/experiment_openrouter_variant.html",
        title=cell.title,
        description=cell.description,
    )
    return _render_public_page(
        settings,
        page,
        path=path,
        site_url=canonical_public_url(settings, path),
        canonical_url_override=canonical_public_url(
            settings,
            "/openrouter-alternative",
        ),
        robots_meta="noindex,follow",
        extra_context={"variant": cell},
    )


def _region_list_items(
    settings: Settings,
    rows: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Name/URL pairs for a schema.org ItemList, from directory rows that
    already carry a display name and a site-relative href."""
    return [
        {
            "name": str(row["name"]),
            "url": f"https://{settings.trusted_domain}{row['detail_href']}",
        }
        for row in rows
    ]


def public_model_region_html(settings: Settings, slug: str) -> str:
    """Render one jurisdiction directory: /us-ai-models, /eu-ai-models, or
    /china-ai-models.

    The provider and model lists are built from the catalog on every render, the
    way /models is, so a route added to the catalog shows up here without a
    second edit and a route removed stops being advertised. dateModified carries
    the day the page was built, which is what the on-page "as of" stamp reports.
    """
    page = PUBLIC_PAGES[slug]
    region = model_region_evidence(slug)
    path = f"/{slug}"
    canonical_url = canonical_public_url(settings, path)
    provider_items = _region_list_items(
        settings,
        cast(list[Mapping[str, object]], region["provider_rows"]),
    )
    model_rows = [
        model
        for lab in cast(list[Mapping[str, object]], region["labs"])
        for model in cast(list[Mapping[str, object]], lab["models"])
    ]
    model_items = _region_list_items(settings, model_rows[:200])
    return _render_public_page(
        settings,
        page,
        path=path,
        page_key=slug,
        extra_context={"region": region},
        extra_json_ld=(
            {
                "@type": "WebPage",
                "name": page.title,
                "url": canonical_url,
                "description": page.description,
                "dateModified": datetime.now(UTC).date().isoformat(),
            },
            _item_list_node(
                name=f"Providers operated from {region['country_label']}",
                items=provider_items,
            ),
            _item_list_node(
                name=f"Models built by labs in {region['country_label']}",
                items=model_items,
            ),
        ),
    )


def public_competitor_compare_index_html(settings: Settings) -> str:
    grouped: dict[str, list[CompetitorComparison]] = {}
    for comparison in COMPETITOR_COMPARISONS:
        grouped.setdefault(comparison.category, []).append(comparison)
    path = "/compare"
    canonical_url = canonical_public_url(settings, path)
    items: list[dict[str, object]] = [
        {
            "name": comparison.title,
            "url": f"https://{settings.trusted_domain}{comparison.href}",
        }
        for comparison in COMPETITOR_COMPARISONS
    ]
    return (
        _env()
        .get_template("public/competitor_compare_index.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=canonical_url,
            canonical_url=canonical_url,
            title="AI Gateway Comparisons | TrustedRouter",
            heading="AI gateway comparisons",
            description=(
                "Compare TrustedRouter with hosted model marketplaces, AI gateways, cloud model "
                "platforms, intelligent routers, and confidential inference services."
            ),
            comparisons_by_category=tuple(
                (category, tuple(comparisons)) for category, comparisons in grouped.items()
            ),
            comparison_count=len(COMPETITOR_COMPARISONS),
            category_count=len(grouped),
            source_count=sum(len(comparison.sources) for comparison in COMPETITOR_COMPARISONS),
            verified_on_label=datetime.fromisoformat(COMPETITOR_COMPARISONS_VERIFIED_ON).strftime(
                "%B %-d, %Y"
            ),
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(settings, (("Home", "/"), ("AI gateway comparisons", path))),
                _item_list_node(name="TrustedRouter gateway comparisons", items=items),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_competitor_compare_html(settings: Settings, slug: str) -> str | None:
    comparison = competitor_comparison(slug)
    if comparison is None:
        return None
    path = comparison.href
    canonical_url = canonical_public_url(settings, path)
    verified_on_label = datetime.fromisoformat(COMPETITOR_COMPARISONS_VERIFIED_ON).strftime(
        "%B %-d, %Y"
    )
    page_node: dict[str, object] = {
        "@type": "WebPage",
        "name": comparison.title,
        "url": canonical_url,
        "description": comparison.description,
        "dateModified": COMPETITOR_COMPARISONS_VERIFIED_ON,
        "about": [
            {"@type": "Organization", "name": "TrustedRouter"},
            {"@type": "Organization", "name": comparison.name},
        ],
    }
    template_name = (
        PUBLIC_PAGES[f"compare/{comparison.slug}"].template
        if comparison.custom_page
        else "public/competitor_compare.html"
    )
    return (
        _env()
        .get_template(template_name)
        .render(
            api_base_url=settings.api_base_url,
            site_url=canonical_url,
            canonical_url=canonical_url,
            title=f"{comparison.title} | AI Gateway Comparison",
            heading=comparison.title,
            description=comparison.description,
            comparison=comparison,
            related_comparisons=related_comparisons(comparison),
            verified_on_label=verified_on_label,
            faq_items=comparison.faq_items,
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(
                    settings,
                    (("Home", "/"), ("Comparisons", "/compare"), (comparison.name, path)),
                ),
                page_node,
                _faq_node(comparison.faq_items),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def _rerank_example_model() -> str | None:
    """Choose a currently listed reranker, retaining the known example when available."""
    listed = [m.id for m in MODELS.values()
              if m.supports_rerank and is_publicly_listed(m)]
    return "voyage/rerank-2.5" if "voyage/rerank-2.5" in listed else next(iter(listed), None)


def _render_public_page(
    settings: Settings,
    page: PublicPage,
    *,
    path: str,
    page_key: str | None = None,
    site_url: str | None = None,
    canonical_url_override: str | None = None,
    robots_meta: str | None = None,
    extra_context: Mapping[str, object] | None = None,
    extra_json_ld: Sequence[dict[str, object]] = (),
    signin_origin: str | None = None,
) -> str:
    canonical_url = canonical_url_override or canonical_public_url(settings, path)
    resolved_site_url = site_url or canonical_url
    catalog_evidence = (
        seo_catalog_evidence(page_key, test_mode=settings.environment == "test")
        if page_key is not None and page.template.startswith("public/seo_")
        else None
    )
    verified_on_label: str | None = None
    page_specific_json_ld: tuple[dict[str, object], ...] = ()
    if page_key == "openrouter-alternative":
        verified_on_label = datetime.fromisoformat(OPENROUTER_ALTERNATIVES_UPDATED_ON).strftime(
            "%B %-d, %Y"
        )
        page_specific_json_ld = (
            {
                "@type": "WebPage",
                "name": page.title,
                "url": canonical_url,
                "description": page.description,
                "dateModified": OPENROUTER_ALTERNATIVES_UPDATED_ON,
            },
            _item_list_node(
                name="OpenRouter alternatives compared by TrustedRouter",
                items=[
                    {
                        "name": name,
                        "url": f"https://{settings.trusted_domain}{href}",
                    }
                    for name, href in OPENROUTER_ALTERNATIVE_ITEMS
                ],
            ),
        )
    return (
        _env()
        .get_template(page.template)
        .render(
            api_base_url=settings.api_base_url,
            control_plane_api_base_url=f"https://{settings.trusted_domain}/v1",
            rerank_example_model=_rerank_example_model(),
            site_url=resolved_site_url,
            canonical_url=canonical_url,
            title=f"{page.title} | TrustedRouter",
            heading=page.title,
            description=page.description,
            # Absolute, environment-correct card URL so link unfurls work in
            # staging/preview too. Uses the page's tailored card only once the
            # PNG actually exists on disk — so we can declare og_card now and
            # each card auto-activates the moment its image is generated into
            # static/og/, with zero risk of a 404 unfurl in the meantime.
            og_image=_og_image_url(settings, page.og_card),
            og_image_alt=page.og_alt or "TrustedRouter, end-to-end encrypted AI routing",
            robots_meta=robots_meta,
            faq_items=page.faq_items,
            catalog_evidence=catalog_evidence,
            # Guide pages share one layout: a header without buttons and the
            # comparison pages' closing band. /openrouter-alternative keeps its
            # own hero and buttons.
            guide_page=page.template.startswith("public/seo_") and page_key != "openrouter-alternative",
            setup_guide=page_key in SETUP_GUIDE_PAGES,
            verified_on_label=verified_on_label,
            json_ld_blob=_json_ld_graph(
                settings,
                _organization_node(settings),
                _breadcrumb_node(settings, (("Home", "/"), (page.title, path))),
                *page_specific_json_ld,
                *extra_json_ld,
                _faq_node(page.faq_items),
                _catalog_evidence_item_list_node(settings, catalog_evidence),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=(
                f"{signin_origin}/?reason=signin" if signin_origin else settings.wallet_signin_href
            ),
            static_version=_static_version(settings),
            provider_catalog_example_json=json.dumps(
                PROVIDER_CATALOG_EXAMPLE,
                indent=2,
            ),
            provider_catalog_v2_example_json=json.dumps(
                PROVIDER_CATALOG_V2_EXAMPLE,
                indent=2,
            ),
            provider_model_documentation_example_json=json.dumps(
                PROVIDER_MODEL_DOCUMENTATION_EXAMPLE,
                indent=2,
            ),
            **dict(extra_context or {}),
        )
    )


def public_not_found_html(
    settings: Settings, requested_path: str, *, signin_origin: str | None = None
) -> str:
    # ASGI paths are decoded user input, not the trusted paths of published pages.
    safe_path = "/" + quote(requested_path.lstrip("/"), safe="/")
    return _render_public_page(
        settings,
        _NOT_FOUND_PAGE,
        path=safe_path,
        site_url=f"https://{settings.trusted_domain}{safe_path}",
        robots_meta="noindex,follow",
        signin_origin=signin_origin,
    )


def public_not_found_markdown(settings: Settings, requested_path: str) -> str:
    """A 404 body an agent can act on instead of a dead end.

    A bare status line tells a crawler the path is wrong and nothing about
    where the content it wanted actually lives, so the usual recovery is to
    guess more paths. Naming the machine-readable indexes turns one 404 into
    the start of a correct traversal: llms.txt is the curated entry point,
    sitemap.xml is the exhaustive one, and openapi.json is the API surface.

    Kept deliberately short. This is an error body, not a site map, and an
    agent that has just been told "not here" should not have to read a page of
    prose to find the index.
    """
    domain = settings.trusted_domain
    safe_path = requested_path if requested_path.startswith("/") else f"/{requested_path}"
    return "\n".join(
        (
            "# 404 Not Found",
            "",
            f"`{safe_path}` does not exist on {domain}.",
            "",
            "## Where to look instead",
            "",
            *(
                (f"- Get an API key (for agents): https://{domain}/auth.md",)
                if settings.agent_login_public
                else ()
            ),
            f"- Site index for agents: https://{domain}/llms.txt",
            f"- Full URL list: https://{domain}/sitemap.xml",
            f"- Documentation index: https://{domain}/docs",
            f"- OpenAPI specification: https://{domain}/openapi.json",
            f"- Model catalog (public, no API key): https://{domain}/v1/models",
            f"- Status: https://status.{domain}/",
            "",
            "The API base URL is https://api." + domain + "/v1 and is OpenAI compatible.",
            "",
        )
    )


def public_blog_index_html(settings: Settings) -> str:
    site_url = f"https://{settings.trusted_domain}/blog"
    return (
        _env()
        .get_template("public/blog_index.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=site_url,
            title="Blog | TrustedRouter",
            heading="TrustedRouter blog",
            description=(
                "Read TrustedRouter engineering notes on attested AI routing, model evaluations, "
                "provider privacy, confidential compute, reliability, and open source infrastructure."
            ),
            featured=_featured_blog_posts(settings),
            posts=_blog_index_posts(settings),
            json_ld_blob=_blog_index_json_ld(settings),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_blog_post_html(settings: Settings, slug: str) -> str | None:
    post = published_post(slug)
    if post is None:
        return None
    site_url = f"https://{settings.trusted_domain}{post.href}"
    return (
        _env()
        .get_template("public/blog_post.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=site_url,
            title=f"{post.title} | TrustedRouter",
            heading=post.title,
            description=post.description,
            post=post,
            og_image=_blog_og_image(settings, post),
            og_image_alt=post.title,
            json_ld_blob=_blog_post_json_ld(settings, post),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_legal_html(settings: Settings) -> str:
    packet = procurement_packet(settings)
    return (
        _env()
        .get_template("public/legal.html")
        .render(
            # /legal is the procurement page: the entity, EIN and DUNS are
            # already rendered here for humans, and this is the machine-readable
            # form of the same facts.
            json_ld_blob=_json_ld_graph(settings),
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/legal",
            title="Legal And Procurement Packet | TrustedRouter",
            heading="Legal and procurement packet",
            description=(
                "Review TrustedRouter's legal and procurement packet, operating entity, DPA, BAA, "
                "subprocessors, security controls, and compliance readiness for confidential workloads."
            ),
            packet=packet,
            entity=legal_entity(settings),
            subprocessors=subprocessor_packet(),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_about_html(settings: Settings) -> str:
    path = "/about"
    page_url = f"https://{settings.trusted_domain}{path}"
    return (
        _env()
        .get_template("public/about.html")
        .render(
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(settings, (("Home", "/"), ("About", path))),
                {
                    "@type": "AboutPage",
                    "name": "About TrustedRouter",
                    "url": page_url,
                    "description": (
                        "TrustedRouter is operated by Lore Hex Corp and provides an "
                        "OpenAI-compatible, attested AI routing service."
                    ),
                    "mainEntity": {"@id": f"https://{settings.trusted_domain}/#organization"},
                },
            ),
            api_base_url=settings.api_base_url,
            site_url=page_url,
            title="About TrustedRouter | Company, Product & Trust",
            heading="About TrustedRouter",
            description=(
                "Meet the company behind TrustedRouter, review its legal identity, product, "
                "open-source infrastructure, customers, and independently checkable trust evidence."
            ),
            entity=legal_entity(settings),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_contact_html(settings: Settings) -> str:
    path = "/contact"
    page_url = f"https://{settings.trusted_domain}{path}"
    return (
        _env()
        .get_template("public/contact.html")
        .render(
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(settings, (("Home", "/"), ("Contact", path))),
                {
                    "@type": "ContactPage",
                    "name": "Contact TrustedRouter",
                    "url": page_url,
                    "description": (
                        "Direct product, business, support, security, privacy, legal, and "
                        "procurement contact details for TrustedRouter and Lore Hex Corp."
                    ),
                    "mainEntity": {"@id": f"https://{settings.trusted_domain}/#organization"},
                },
            ),
            api_base_url=settings.api_base_url,
            site_url=page_url,
            title="Contact TrustedRouter | Support, Security & Business",
            heading="Contact TrustedRouter",
            description=(
                "Contact Lore Hex Corp for TrustedRouter product, business, support, security, "
                "privacy, legal, procurement, billing, and account questions."
            ),
            entity=legal_entity(settings),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_privacy_html(settings: Settings) -> str:
    path = "/privacy"
    page_url = f"https://{settings.trusted_domain}{path}"
    return (
        _env()
        .get_template("public/privacy.html")
        .render(
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(settings, (("Home", "/"), ("Privacy", path))),
                {
                    "@type": "WebPage",
                    "name": "TrustedRouter Privacy Policy",
                    "url": page_url,
                    "dateModified": "2026-08-24",
                    "about": {"@id": f"https://{settings.trusted_domain}/#organization"},
                },
            ),
            api_base_url=settings.api_base_url,
            site_url=page_url,
            title="Privacy Policy | TrustedRouter",
            heading="Privacy policy",
            description=(
                "Read how Lore Hex Corp collects, uses, shares, retains, and protects account, billing, "
                "usage, and technical information when you use TrustedRouter services."
            ),
            entity=legal_entity(settings),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_sms_html(settings: Settings) -> str:
    """The SMS program disclosure page.

    Exists because A2P campaign vetting has to VERIFY an opt-in it cannot reach:
    ours happens in account settings, behind a sign-in, so a reviewer sees
    nothing. This page publishes the exact consent language and the steps, which
    is the only way a web-form opt-in behind auth can be checked from outside.
    """
    return (
        _env()
        .get_template("public/sms.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/sms",
            title="SMS Program | TrustedRouter",
            heading="SMS alerts and verification",
            description=(
                "How TrustedRouter SMS alerts and one-time verification codes work: who receives "
                "them, the exact opt-in consent language, opt-out keywords, frequency, and cost."
            ),
            entity=legal_entity(settings),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_terms_html(settings: Settings) -> str:
    return (
        _env()
        .get_template("public/terms.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/terms",
            title="Terms of Service | TrustedRouter",
            heading="Terms of service",
            description=(
                "Review the terms governing access to TrustedRouter services, accounts, API usage, "
                "billing, acceptable use, intellectual property, warranties, and service limitations."
            ),
            entity=legal_entity(settings),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_support_html(settings: Settings) -> str:
    return (
        _env()
        .get_template("public/support.html")
        .render(
            # The page an assistant reaches for a contact query, so the
            # contactPoint block belongs here more than anywhere.
            json_ld_blob=_json_ld_graph(settings),
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/support",
            title="Support | TrustedRouter",
            heading="TrustedRouter support",
            description=(
                "Contact TrustedRouter for product, account, API, billing, provider, integration, "
                "privacy, plugin, security, incident, and responsible disclosure support."
            ),
            entity=legal_entity(settings),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_bedrock_group_buy_html(
    settings: Settings,
    *,
    snapshot: BedrockGroupBuyPublicSnapshot,
    signed_in: bool,
    pledge: BedrockGroupBuyPledge | None,
    form_values: Mapping[str, object],
    notice: str = "",
    error: str = "",
    share_after_commit: bool = False,
) -> str:
    progress_width = min(snapshot.progress_basis_points, 10_000) / 100
    return (
        _env()
        .get_template("public/bedrock_group_buy.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/bedrock-group-buy",
            title="The $1M Amazon Bedrock Group Buy | TrustedRouter",
            heading="Buy Bedrock together. Keep 10%.",
            description=(
                "Join founders and teams combining annual Amazon Bedrock commitments "
                "through TrustedRouter. At $1 million per month, the group negotiates "
                "as one buyer and every participant shares the savings."
            ),
            og_image=(f"https://{settings.trusted_domain}/static/og/bedrock-group-buy.png"),
            og_image_alt=("TrustedRouter Bedrock Group Buy: $1 million per month and 10% savings"),
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(
                    settings,
                    (("Home", "/"), ("Bedrock Group Buy", "/bedrock-group-buy")),
                ),
            ),
            snapshot=snapshot,
            monthly_minimum=formatted_campaign_money(snapshot.monthly_minimum_microdollars),
            expected_bedrock=formatted_campaign_money(
                snapshot.expected_bedrock_monthly_microdollars
            ),
            expected_all_llm=formatted_campaign_money(
                snapshot.expected_all_llm_monthly_microdollars
            ),
            annual_minimum=formatted_campaign_money(snapshot.annual_minimum_microdollars),
            annual_savings=formatted_campaign_money(snapshot.annual_savings_microdollars),
            goal_remaining=formatted_campaign_money(snapshot.goal_remaining_microdollars),
            progress_percent=Decimal(snapshot.progress_basis_points) / Decimal(100),
            progress_width=f"{progress_width:.2f}",
            signed_in=signed_in,
            has_pledge=pledge is not None,
            form_values=form_values,
            spend_sources=BEDROCK_GROUP_BUY_SPEND_SOURCES,
            notice=notice,
            error=error,
            share_after_commit=share_after_commit,
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_dpa_html(settings: Settings) -> str:
    return (
        _env()
        .get_template("public/legal_dpa.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/legal/dpa",
            title="DPA Draft | TrustedRouter",
            heading="Data Processing Addendum draft",
            description=(
                "Draft DPA terms for customer counsel review. Production legal workloads require a signed agreement or written exception."
            ),
            entity=legal_entity(settings),
            subprocessors=subprocessor_packet(),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_baa_html(settings: Settings) -> str:
    return (
        _env()
        .get_template("public/legal_baa.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/legal/baa",
            title="BAA Draft | TrustedRouter",
            heading="Business Associate Agreement draft",
            description=(
                "Review TrustedRouter's draft Business Associate Agreement for HIPAA workloads, "
                "including safeguards, breach duties, subcontractors, termination, and route restrictions."
            ),
            entity=legal_entity(settings),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_soc2_readiness_html(settings: Settings) -> str:
    packet = soc2_readiness_packet(settings)
    return (
        _env()
        .get_template("public/legal_soc2_readiness.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/legal/soc2-readiness",
            title="SOC 2 Type II Observation Window | TrustedRouter",
            heading="SOC 2 Type II in progress",
            description=(
                "TrustedRouter is in its SOC 2 Type II observation window. Review the readiness "
                "documentation and target scope. No independent SOC 2 report has been issued yet."
            ),
            entity=legal_entity(settings),
            packet=packet,
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_hipaa_readiness_html(settings: Settings) -> str:
    packet = hipaa_readiness_packet(settings)
    return (
        _env()
        .get_template("public/legal_hipaa_readiness.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/legal/hipaa-readiness",
            title="HIPAA Readiness | TrustedRouter",
            heading="HIPAA readiness",
            description=(
                "Review TrustedRouter's HIPAA readiness package, administrative and technical safeguards, "
                "risk analysis, incident duties, and BAA requirements before sending PHI."
            ),
            entity=legal_entity(settings),
            packet=packet,
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_subprocessors_html(settings: Settings) -> str:
    return (
        _env()
        .get_template("public/legal_subprocessors.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/legal/subprocessors",
            title="Subprocessors | TrustedRouter",
            heading="Subprocessors",
            description=(
                "Review platform vendors and downstream model providers used by TrustedRouter, "
                "including purpose, data categories, location, retention posture, and policy sources."
            ),
            entity=legal_entity(settings),
            subprocessors=subprocessor_packet(),
            provider_subprocessors=provider_subprocessor_rows(),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def procurement_json(settings: Settings) -> str:
    return json.dumps(procurement_packet(settings), sort_keys=True, indent=2)


def soc2_readiness_json(settings: Settings) -> str:
    return json.dumps(soc2_readiness_packet(settings), sort_keys=True, indent=2)


def hipaa_readiness_json(settings: Settings) -> str:
    return json.dumps(hipaa_readiness_packet(settings), sort_keys=True, indent=2)


def subprocessors_json(settings: Settings) -> str:
    return json.dumps(subprocessor_packet(), sort_keys=True, indent=2)



def _price_label(microdollars: int) -> str:
    dollars = microdollars / 1_000_000
    if dollars >= 1:
        return f"${dollars:,.2f}"
    return "$" + f"{dollars:.4f}".rstrip("0").rstrip(".")


def _models_hero_price_bars(all_models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The /models hero chart: output price per 1M tokens for the Popular models.

    Read from the same catalog rows as the cards below, so the chart follows
    price changes on its own. While the GLM 5.3 Flash launch offer runs, that
    row shows the offer route's price and links to it.
    """
    offer = launch_offer_facts()
    rows: list[dict[str, Any]] = []
    for model in all_models:
        if model.get("featured_rank") is None or model.get("completion_price_sort") is None:
            continue
        price = int(model["completion_price_sort"])
        href = str(model.get("detail_href") or "")
        is_offer = offer is not None and model["id"] == LAUNCH_OFFER_BASE_MODEL_ID and offer.output_microdollars < price
        if is_offer and offer is not None:
            price = offer.output_microdollars
            href = f"/models/{LAUNCH_OFFER_MODEL_ID}"
        if price <= 0 or not href:
            continue
        rows.append(
            {
                # "DeepSeek: DeepSeek V4 Flash 0731" -> "DeepSeek V4 Flash"
                "name": re.sub(r" \d{4}$", "", str(model["name"]).split(": ", 1)[-1]),
                "publisher_slug": model.get("publisher_slug"),
                "provider": model.get("provider"),
                "price": price,
                "label": _price_label(price),
                "href": href,
                "offer": is_offer,
                "rank": model["featured_rank"],
            }
        )
    rows = sorted(sorted(rows, key=lambda row: row["rank"])[:6], key=lambda row: row["price"])
    if not rows:
        return rows
    low = math.log10(5_000)
    high = math.log10(max(row["price"] for row in rows) * 1.25)
    for row in rows:
        share = (math.log10(max(row["price"], 5_000)) - low) / (high - low)
        row["width"] = f"{max(3.0, min(100.0, share * 100)):.1f}%"
    return rows


def _popular_price_bars(*, test_mode: bool) -> list[dict[str, Any]]:
    """The price-bars chart for heroes outside /models (e.g. /pricing)."""
    return _models_hero_price_bars(
        [
            _model_view(model, test_mode=test_mode)
            for model in MODELS.values()
            if model.id in _MODEL_DISCOVERY_PRIORITY_INDEX
            and is_publicly_listed(model)
            and not is_listing_alias(model.id, MODELS)
        ]
    )


# Strongest level first. "open" is every model; each other level keeps the
# models with at least one route at that level, matching the row badges.
_CATALOG_PRIVACY_OPTIONS: tuple[dict[str, str], ...] = (
    {
        "id": "trusted",
        "label": "Trusted",
        "use": "For confidential work with selected operators.",
        "detail": "Verified routes only from operators selected for physical security and reliability history.",
    },
    {
        "id": "confidential",
        "label": "Verified",
        "use": "For client material, regulated records and source code.",
        "detail": "Attested hardware, end-to-end encryption, zero retention.",
    },
    {
        "id": "zdr",
        "label": "Zero data retention",
        "use": "For internal business content that isn't regulated.",
        "detail": "Providers with a documented zero-retention commitment.",
    },
    {
        "id": "open",
        "label": "Open",
        "use": "For public data, testing and evaluations.",
        "detail": "Any provider. TrustedRouter doesn't log prompts or outputs; provider policies apply.",
    },
)

_CATALOG_ORIGIN_OPTIONS: tuple[dict[str, str], ...] = (
    {"id": "us", "label": "United States"},
    {"id": "cn", "label": "China"},
    {"id": "eu", "label": "Europe"},
    {"id": "ca", "label": "Canada"},
)

_EUROPE_ORIGIN_COUNTRIES = EU_MEMBER_COUNTRIES | {"GB", "CH", "NO"}


def _catalog_row_facts(model: Mapping[str, object]) -> dict[str, object]:
    """Origin and strongest privacy level for one /models table row."""
    origin = model_origin_for_model_id(str(model["id"]))
    country = origin.country if origin is not None else None
    if country in {"US", "CN", "CA"}:
        origin_group = country.lower()
    elif country in _EUROPE_ORIGIN_COUNTRIES:
        origin_group = "eu"
    else:
        origin_group = "other" if country else ""
    confidential = bool(model.get("e2e_available")) and bool(model.get("zdr_available"))
    if confidential and model.get("trusted_available"):
        privacy_level = "trusted"
    elif confidential:
        privacy_level = "confidential"
    elif model.get("zdr_available"):
        privacy_level = "zdr"
    else:
        privacy_level = "open"
    maker = str(model.get("provider") or "")
    name = str(model.get("name") or "")
    # Lead with the maker for search: catalog names often read "Maker: Model"
    # already; otherwise prefix the publisher unless the name starts with it.
    model_id = str(model["id"])
    prefix, separator, rest = name.partition(": ")
    if separator and prefix and rest:
        # "DeepSeek: DeepSeek V4" shows as "DeepSeek V4", not "DeepSeek DeepSeek V4".
        maker_label = "" if rest.lower().startswith(prefix.lower()) else prefix
        short_name = rest
    elif name == model_id and "/" in name:
        # No display name in the catalog: show the slug after the maker.
        maker_label = origin.lab_name if origin is not None else maker
        short_name = name.split("/", 1)[1]
    elif maker and not name.lower().startswith(maker.lower()):
        maker_label, short_name = maker, name
    else:
        maker_label, short_name = "", name
    return {
        "origin_country": country or "",
        "origin_group": origin_group,
        "origin_lab": origin.lab_name if origin is not None else "",
        "privacy_level": privacy_level,
        "maker_label": maker_label,
        "short_name": short_name,
        "input_price_short": _short_price(model.get("prompt_price_sort")),
        "output_price_short": _short_price(model.get("completion_price_sort")),
        "cached_price_short": _short_price(model.get("cached_price_sort")),
    }


def _short_price(micro_dollars: object) -> str:
    """$ per 1M tokens to three significant figures, as the catalog table shows it."""
    if not isinstance(micro_dollars, int | float) or micro_dollars <= 0:
        return ""
    dollars = micro_dollars / 1_000_000
    if dollars >= 1000:
        return f"${dollars:,.0f}"
    short = f"{dollars:.3g}"
    if "e" in short:
        short = f"{float(short):.8f}".rstrip("0").rstrip(".")
    return f"${short}"


# TrustedRouter routes pinned above the model list on /models. They are the
# routes customers call to use Pool's Advanced and Professional grades.
PINNED_CATALOG_ROUTE_IDS: tuple[str, ...] = (ADVANCED_MODEL_ID, PROFESSIONAL_MODEL_ID)


def _pinned_catalog_routes(all_models: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """The pinned routes, each with the models it sends requests to, first choice first."""
    by_id = {str(model["id"]): model for model in all_models}
    routes: list[dict[str, object]] = []
    for route_id in PINNED_CATALOG_ROUTE_IDS:
        view = by_id.get(route_id)
        if view is None:
            continue
        members = [
            by_id[member.id] for member in meta_candidate_models(route_id) if member.id in by_id
        ]
        if not members:
            continue
        member_names = " ".join(
            f"{member['id']} {member.get('name') or ''} {member.get('maker_label') or ''}".lower()
            for member in members
        )
        input_prices = [
            price for m in members if isinstance(price := m.get("prompt_price_sort"), int | float)
        ]
        output_prices = [
            price
            for m in members
            if isinstance(price := m.get("completion_price_sort"), int | float)
        ]
        routes.append(
            {
                **view,
                "members": members,
                "member_search_text": member_names,
                "input_from": _short_price(min(input_prices, default=None)),
                "output_from": _short_price(min(output_prices, default=None)),
            }
        )
    return routes


def public_models_html(settings: Settings, *, model_filter: str = "all") -> str:
    from trusted_router.homepage import (
        callable_catalog_counts,
        callable_catalog_flags,
        public_catalog_claim,
    )

    direct, callable_ids = callable_catalog_counts()
    test_mode = settings.environment == "test"
    all_models = [_model_view(model, test_mode=test_mode) for model in MODELS.values()
                  if is_publicly_listed(model) and not is_listing_alias(model.id, MODELS)]
    # Only models a request can use: the same test as the API's callable count. A model only
    # usable with the customer's own key says so instead of "0 providers"; a router with no
    # provider routes of its own links to its details, as the other routers do.
    callable_flags = callable_catalog_flags()
    if callable_flags:
        all_models = [m for m in all_models if any(callable_flags.get(str(m["id"]), ()))]
        for model in all_models:
            credits, own_key = callable_flags[str(model["id"])]
            if own_key and not credits:
                model.update(own_key_only=True, endpoints_url=None)
            elif model.get("endpoints_url") and not model.get("provider_count"):
                model["endpoints_url"] = None
    all_models.sort(key=_model_discovery_sort_key)
    for model in all_models:
        model.update(_catalog_row_facts(model))
    pinned_routes = _pinned_catalog_routes(all_models)
    pinned_ids = {route["id"] for route in pinned_routes}
    models = [model for model in all_models if model["id"] not in pinned_ids]
    # Privacy and open weights are filtered in the browser so the controls can be
    # combined; the old ?filter= links preselect those controls. US and EU route
    # filters have no control on the page and stay server-side for old links.
    normalized_filter = model_filter.strip().lower()
    if normalized_filter in {"open", "open-weight"}:
        normalized_filter = "open"
    elif normalized_filter == "us":
        models = [model for model in models if model.get("us_provider_available")]
    elif normalized_filter == "eu":
        models = [model for model in models if model.get("eu_focused_provider_available")]
    elif normalized_filter in {"e2e", "e2ee", "verified", "confidential"}:
        normalized_filter = "confidential"
    elif normalized_filter not in {"zdr", "trusted"}:
        normalized_filter = "all"
    item_list_rows: list[dict[str, object]] = []
    for model in [*pinned_routes, *models]:
        if not model.get("detail_href"):
            continue
        item_list_row: dict[str, object] = {
            "name": str(model["name"]),
            "url": f"https://{settings.trusted_domain}{model['detail_href']}",
        }
        item_list_rows.append(item_list_row)
    item_list_rows = item_list_rows[:200]
    return (
        _env()
        .get_template("public/models.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/models",
            title="AI Models: Prices, Providers & API Routes | TrustedRouter",
            heading="Models",
            description=(
                f"Compare {public_catalog_claim()} by price, context window, provider, "
                "privacy policy, and live API routes. Filter open-weight, US, and EU options."
            ),
            models=models,
            pinned_routes=pinned_routes,
            direct_model_count=direct,
            routing_model_count=callable_ids - direct,
            hero_price_bars=_models_hero_price_bars(all_models),
            total_model_count=len(all_models),
            # Count the complete public provider catalog, not only providers with
            # a currently routable model. TrustedRouter itself is the router,
            # rather than an upstream provider.
            total_provider_count=sum(provider.slug != "trustedrouter" for provider in providers_for_display()),
            initial_page_size=MODEL_DISCOVERY_PAGE_SIZE,
            active_filter=normalized_filter,
            model_kinds=MODEL_KINDS,
            privacy_options=_CATALOG_PRIVACY_OPTIONS,
            origin_options=_CATALOG_ORIGIN_OPTIONS,
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(settings, (("Home", "/"), ("Models", "/models"))),
                _item_list_node(
                    name="TrustedRouter model catalog",
                    items=item_list_rows,
                    include_count=False,
                ),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def _model_discovery_sort_key(model: Mapping[str, object]) -> tuple[int, int, str]:
    model_id = str(model["id"])
    featured_rank = _MODEL_DISCOVERY_PRIORITY_INDEX.get(model_id)
    if featured_rank is not None:
        return (0, featured_rank, "")
    section = 2 if model.get("is_meta") else 1
    raw_provider_count = model.get("provider_count")
    provider_count = raw_provider_count if isinstance(raw_provider_count, int) else 0
    return (section, -provider_count, str(model["name"]).casefold())


def public_benchmarks_html(settings: Settings) -> str:
    test_mode = settings.environment == "test"
    return (
        _env()
        .get_template("public/seo_index.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/benchmarks",
            title="Benchmarks | TrustedRouter",
            heading="Benchmarks",
            description=(
                "Review AI model benchmark scores, cited evaluation sources, provider route "
                "measurements, and current performance evidence across the TrustedRouter catalog."
            ),
            page_kind="benchmarks",
            models=_seo_model_rows(test_mode=test_mode),
            providers=[_provider_view(provider) for provider in providers_for_display()],
            benchmark_links=list(_BENCHMARK_INDEX_LINKS),
            monthly_reports=[
                monthly_benchmark_report_view(report) for report in monthly_benchmark_reports()
            ],
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_benchmark_reports_index_html(settings: Settings) -> str:
    reports = [monthly_benchmark_report_view(report) for report in monthly_benchmark_reports()]
    return (
        _env()
        .get_template("public/benchmark_reports_index.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/benchmarks/reports",
            title="Monthly LLM Provider Benchmark Reports | TrustedRouter",
            heading="Monthly benchmark reports",
            description=(
                "Stable monthly reports of measured LLM provider availability, time to first "
                "token, throughput, and model-route performance from TrustedRouter production."
            ),
            reports=reports,
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(
                    settings,
                    (
                        ("Home", "/"),
                        ("Benchmarks", "/benchmarks"),
                        ("Monthly reports", "/benchmarks/reports"),
                    ),
                ),
                _item_list_node(
                    name="TrustedRouter monthly benchmark reports",
                    items=[
                        {
                            "name": f"{report['period_label']} benchmark report",
                            "url": (
                                f"https://{settings.trusted_domain}/benchmarks/reports/"
                                f"{report['period']}"
                            ),
                        }
                        for report in reports
                    ],
                ),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_benchmark_report_html(settings: Settings, period: str) -> str | None:
    report = monthly_benchmark_report(period)
    if report is None:
        return None
    view = monthly_benchmark_report_view(report)
    site_path = f"/benchmarks/reports/{period}"
    return (
        _env()
        .get_template("public/benchmark_report.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}{site_path}",
            title=f"{view['period_label']} LLM Provider Benchmark Report | TrustedRouter",
            heading=f"{view['period_label']} LLM provider benchmark report",
            description=_benchmark_report_description(view),
            report=view,
            json_ld_blob=json.dumps(
                {
                    "@context": "https://schema.org",
                    "@type": "Dataset",
                    "name": f"TrustedRouter {view['period_label']} LLM provider benchmarks",
                    "description": (
                        "Privacy-safe production route measurements for provider availability, "
                        "time to first token, throughput, and model-route performance."
                    ),
                    "temporalCoverage": period,
                    "measurementTechnique": (
                        "Organic route observations and synthetic probes with exact nearest-rank "
                        "percentiles, failure-owner classification, and Wilson confidence ranking."
                    ),
                    "url": f"https://{settings.trusted_domain}{site_path}",
                    "distribution": {
                        "@type": "DataDownload",
                        "encodingFormat": "application/json",
                        "contentUrl": f"https://{settings.trusted_domain}{site_path}.json",
                    },
                },
                separators=(",", ":"),
                sort_keys=True,
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def _benchmark_report_description(view: Mapping[str, object]) -> str:
    lead = (
        f"Measured availability, TTFT, throughput, and route results across "
        f"{view['provider_count_label']} providers and {view['model_count_label']} "
        f"models during {view['period_label']}"
    )
    return fit_seo_description((f"{lead}, with reproducible methodology and JSON.", f"{lead}."))


def public_leaderboard_html(settings: Settings, snapshot: dict[str, object]) -> str:
    """Render the public performance leaderboard from a precomputed snapshot.

    `snapshot` is the output of `aggregate_leaderboard()` plus a `generated_at`
    timestamp. Model links use the same performance window as the sitemap.
    """
    snapshot = validated_model_snapshot(snapshot)
    comparison, percentile_window = performance_snapshot(test_mode=settings.environment == "test")
    hosts = _performance_hosts_by_model(comparison["models"])
    by_model = _canonical_performance_rows(hosts)
    # The recent sample often has only one timed probe per host. Prefer
    # weekly peers, but never mix windows or rank a weekly view against today.
    if snapshot.get("window") in ("7d", "30d", "24h") or percentile_window == "24h":
        percentile_window = str(snapshot.get("window", "24h"))
        if snapshot["models"] is not comparison["models"]:
            hosts = _performance_hosts_by_model(cast(list[dict[str, Any]], snapshot["models"]))
    hrefs = _indexable_performance_hrefs(by_model)
    comparisons = []
    for mid, href in hrefs.items():
        host_count = sum(_measured_throughput(row) is not None for row in by_model[mid])
        if host_count >= 2:
            comparisons.append((href, _seo_model_name(MODELS[mid]), host_count))
    comparisons.sort(key=lambda item: (-item[2], item[1]))
    # A provider-specific tier often has no standalone comparison. Link to
    # the comparison that actually includes it, not a noindex detail page.
    for variant, parent in _COMPARISON_PARENT.items():
        if parent in hrefs and variant in by_model and _public_comparison_model(variant):
            hrefs[variant] = hrefs[parent]
    return (
        _env()
        .get_template("public/leaderboard.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/leaderboard",
            title="LLM Provider & Model Speed Leaderboard | TrustedRouter",
            heading="Provider & model performance",
            description=(
                "Compare first-token latency, uptime and effective throughput across TrustedRouter providers. "
                "See speed percentiles for providers serving the same model."
            ),
            page_kind="leaderboard",
            snapshot=snapshot,
            speed_percentiles=_speed_percentiles(hosts),
            percentile_window=percentile_window,
            performance_hrefs=hrefs,
            speed_comparisons=comparisons,
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(settings, (("Home", "/"), ("Leaderboard", "/leaderboard"))),
                _dataset_node(
                    name="TrustedRouter LLM provider and model speed leaderboard",
                    description=(
                        "Metadata-only measurements for provider TTFT, effective throughput, "
                        "success rate, and excluded probe configuration rows."
                    ),
                    url=f"https://{settings.trusted_domain}/leaderboard",
                    keywords=("LLM latency", "provider benchmarks", "time to first token"),
                ),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def _speed_route_privacy(endpoint: ModelEndpoint) -> str:
    tier = endpoint_privacy_tier(endpoint)
    if tier == PRIVACY_TIER_TRUSTED:
        return "Trusted"
    if tier >= PRIVACY_TIER_CONFIDENTIAL:
        return "Confidential"
    return "ZDR" if tier >= PRIVACY_TIER_ZERO_RETENTION else "Open"


def _short_output_routes(settings: Settings, minimum: int) -> list[dict[str, Any]]:
    """Keep short completions and long-stream generation rates separate."""
    snapshot, _ = performance_snapshot(test_mode=settings.environment == "test")
    hosts = _performance_hosts_by_model(snapshot["models"])
    rows = []
    # Limit the full current-route lookup to models with a short Credits endpoint.
    candidates = {
        ep.model_id for ep in MODEL_ENDPOINTS.values()
        if ep.usage_type == "Credits" and ep.model_id in MODELS
        and 0 < (ep.max_completion_tokens or MODELS[ep.model_id].max_completion_tokens or 0) <= minimum
    }
    for model_id in candidates:
        model = MODELS[model_id]
        if model_id in META_MODEL_IDS or not offers_chat(model) or not _public_comparison_model(model_id):
            continue
        for endpoint in _credits_endpoints(endpoints_for_model(model_id)):
            cap = endpoint.max_completion_tokens or model.max_completion_tokens
            if not cap or cap > minimum:
                continue
            slug = listing_provider(endpoint)
            if slug not in PROVIDERS or PROVIDERS[slug].internal_only:
                continue
            sample = hosts.get(model_id, {}).get(slug, {})
            speed = _measured_throughput(sample)
            if speed is None or speed <= 0:
                continue
            rows.append({
                "id": model_id, "provider": PROVIDERS[slug].name, "cap": cap,
                "speed": speed, "samples": sample["throughput_sample_count"],
            })
    rows.sort(key=lambda row: (-row["speed"], row["id"], row["provider"]))
    return rows


def public_ultrafast_html(settings: Settings, *, metric: str = "generation") -> str:
    from trusted_router.synthetic import fast_routes
    from trusted_router.synthetic.long_output import (
        MIN_STREAM_MS,
        MIN_STREAM_TOKENS,
        ROUTES,
        published_results,
    )
    from trusted_router.synthetic.long_rounds import TARGET, Sample, public_samples, roster

    path = "/leaderboard/ultrafast"
    url = f"https://{settings.trusted_domain}{path}"
    recent = public_samples() if settings.environment == "production" else []
    generation = metric != "answer"
    rows = published_results(recent, generation=generation)
    if rows:
        history = [Sample.model_validate(s) for s in recent if s["outcome"] != "pending"]
        active = set(roster(history, fast_routes.text_pool(), [], None))
        for row in rows:
            pair = row["provider"], row["model"]
            if pair not in active:
                trial = pair not in ROUTES and len(row["samples"]) < fast_routes.TRIAL_SAMPLES
                row["inactive"] = "Trial in progress" if trial else "Outside rotation"
                row["stream_median"] = None
    for row in rows:
        model = MODELS.get(row["model"])
        name = _hero_model_name(model).removesuffix(" on Fireworks") if model else row["model"]
        row["display_name"] = SPEED_MODEL_LABELS.get(row["model"], name)
        # Historical measurements can outlive the exact Credits endpoint.
        if model and row["href"]:
            endpoint = next((
                ep for ep in _credits_endpoints(endpoints_for_model(model.id))
                if ep.provider == row["provider"] and ep.catalog_is_current()
            ), None)
            if endpoint:
                row["privacy"] = _speed_route_privacy(endpoint)
    ranked = [row for row in rows if row["stream_median"] is not None]
    samples = [sample for row in rows for sample in row["samples"]]
    days = sorted({sample["started"][:10] for sample in samples})
    description = (
        f"Compare sustained text speed for {len(rows)} model and provider pairs across "
        f"{len(samples)} streaming requests targeting 10,000 output tokens each."
        if ranked else "Compare model and provider speeds on TrustedRouter using measured tokens per second "
        "and time to first token for streaming requests."
    )
    return _env().get_template("public/ultrafast.html").render(
        api_base_url=settings.api_base_url, site_url=url,
        title="Ultrafast LLM benchmark: 10K output tokens | TrustedRouter",
        heading="Long-output LLM speed" if ranked else "Model speed", description=description,
        page_kind="ultrafast-leaderboard", rows=ranked, days=days,
        short_routes=_short_output_routes(settings, MIN_STREAM_TOKENS),
        generation=generation, target=TARGET,
        rotation_limit=fast_routes.ACTIVE_LIMIT, min_rate=fast_routes.MIN_RATE,
        unranked=[row for row in rows if row["stream_median"] is None],
        min_tokens=MIN_STREAM_TOKENS, min_seconds=MIN_STREAM_MS / 1000,
        streams=sum(row["stream_count"] for row in rows),
        json_ld_blob=_json_ld_graph(
            settings,
            _breadcrumb_node(settings, (("Home", "/"), ("Leaderboard", "/leaderboard"), ("Long output", path))),
            _dataset_node(
                name=f"Ultrafast LLM benchmark through {days[-1]}" if days else "Ultrafast LLM benchmark",
                url=url, description=description,
                keywords=("LLM throughput", "time to first token", "long output", "tokens per second"),
            ),
        ),
        google_enabled=settings.google_oauth_enabled, github_enabled=settings.github_oauth_enabled,
        wallet_signin_href=settings.wallet_signin_href, static_version=_static_version(settings),
    )


def public_video_leaderboard_html(settings: Settings, snapshot: dict[str, object]) -> str:
    return (
        _env()
        .get_template("public/video_leaderboard.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/leaderboard/video",
            title="AI Video Model Speed & Cost Leaderboard | TrustedRouter",
            heading="Video generation performance",
            description=(
                "Measured completion time, reliability, and cost for asynchronous "
                "video models served directly through the attested TrustedRouter gateway."
            ),
            page_kind="video-leaderboard",
            snapshot=snapshot,
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(
                    settings,
                    (
                        ("Home", "/"),
                        ("Leaderboard", "/leaderboard"),
                        ("Video", "/leaderboard/video"),
                    ),
                ),
                _dataset_node(
                    name="TrustedRouter AI video model leaderboard",
                    description=(
                        "Metadata-only measurements for video completion time, "
                        "success rate, and cost per generated second."
                    ),
                    url=f"https://{settings.trusted_domain}/leaderboard/video",
                    keywords=(
                        "AI video generation",
                        "video model latency",
                        "video generation pricing",
                    ),
                ),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_rankings_html(settings: Settings) -> str:
    test_mode = settings.environment == "test"
    return (
        _env()
        .get_template("public/seo_index.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/rankings",
            title="Model Rankings | TrustedRouter",
            heading="Model Rankings",
            description=(
                "Rank AI models by provider diversity, route availability, token pricing, privacy "
                "posture, context length, and measured performance on TrustedRouter."
            ),
            page_kind="rankings",
            models=_seo_model_rows(test_mode=test_mode),
            providers=[_provider_view(provider) for provider in providers_for_display()],
            benchmark_links=list(_BENCHMARK_INDEX_LINKS),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_chat_html(settings: Settings) -> str:
    """Render the public chat playground at /chat.

    The page itself is auth-free — anyone can load it and explore the
    model picker. The Send button is gated client-side on the
    `tr_signed_in=1` companion cookie via the existing
    `hasSignedInHint()` JS in static/dashboard.js; signed-out clicks
    pop the marketing sign-in modal instead of firing any provider
    inference.

    See docs (plan file) for the full architecture.
    """
    return (
        _env()
        .get_template("public/chat.html")
        .render(
            api_base_url=settings.api_base_url.rstrip("/"),
            # Catalog discovery is public control-plane metadata. Keep it
            # same-origin so browsers never depend on gateway CORS policy.
            catalog_base_url="/v1",
            site_url=f"https://{settings.trusted_domain}/chat",
            title="Chat | TrustedRouter",
            heading="Chat",
            description=(
                "Try supported AI models through TrustedRouter and compare up to four responses at "
                "once with visible providers, privacy routes, streaming output, and exact usage costs."
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
            storage_key="tr_chat_state_v1",
        )
    )


def public_fusion_html(settings: Settings) -> str:
    return (
        _env()
        .get_template("public/fusion_playground.html")
        .render(
            api_base_url=settings.api_base_url.rstrip("/"),
            catalog_base_url="/v1",
            site_url=f"https://{settings.trusted_domain}/synth",
            title="Synth | TrustedRouter",
            heading="Synth",
            description=(
                "Run trustedrouter/synth with a configurable model panel, judge and final synthesizer, "
                "provider fallback, streaming output, usage accounting, and attested request handling."
            ),
            og_image=_og_image_url(settings, "synth.png"),
            og_image_alt="TrustedRouter Synth compares a model panel and returns one answer",
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_providers_html(settings: Settings) -> str:
    providers = [
        _provider_view(provider)
        for provider in providers_for_display()
        if provider.slug != "trustedrouter"
    ]
    # Retain the catalog's pinned order within each group, including scoped routes.
    providers.sort(key=lambda view: not view["confidential_inference_verified"])
    return (
        _env()
        .get_template("public/providers.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/providers",
            title="AI Providers: Models, Privacy and Uptime | TrustedRouter",
            heading="Providers",
            description=(
                "Compare AI providers by model coverage, token pricing, zero-retention policy, "
                "region, verified confidential inference, live uptime, and throughput."
            ),
            providers=providers,
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(settings, (("Home", "/"), ("Providers", "/providers"))),
                _item_list_node(
                    name="TrustedRouter provider catalog",
                    include_count=False,
                    items=[
                        {
                            "name": str(provider["name"]),
                            "url": f"https://{settings.trusted_domain}{provider['detail_href']}",
                        }
                        for provider in providers
                    ],
                ),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def _public_provider(slug: str) -> Provider | None:
    provider = PROVIDERS.get(canonical_public_provider_slug(slug.strip(), PROVIDERS))
    return provider if provider and not provider.internal_only else None


def public_featherless_directory_html(settings: Settings, query: str, page: int) -> str | None:
    from trusted_router.featherless_on_demand import directory

    date, names = directory()
    query = query.strip()[:210]
    needle = query.casefold().removeprefix("featherless/")
    matches = [name for name, key in names.items() if needle in key]
    size = 100
    pages = max(1, math.ceil(len(matches) / size))
    if not 1 <= page <= pages:
        return None
    start = (page - 1) * size
    path = "/providers/featherless/models"
    return _env().get_template("public/featherless_directory.html").render(
        api_base_url=settings.api_base_url,
        site_url=f"https://{settings.trusted_domain}{path}",
        robots_meta="noindex,follow" if query or page > 1 else None,
        title="Featherless Model Directory | TrustedRouter",
        description=(
            "Search Featherless community models by publisher or model name. "
            "Check live token prices and use the exact model ID in TrustedRouter Chat or the API."
        ),
        og_image=_absolute_url(settings, provider_og_image_url("featherless")),
        og_image_alt="Featherless models on TrustedRouter",
        as_of=date, count=len(names), query=query, page=page, pages=pages,
        matches=len(matches), names=matches[start:start + size],
        json_ld_blob=_json_ld_graph(settings, _breadcrumb_node(settings, (
            ("Home", "/"), ("Providers", "/providers"),
            ("Featherless", "/providers/featherless"), ("Model directory", path),
        ))),
        google_enabled=settings.google_oauth_enabled,
        github_enabled=settings.github_oauth_enabled,
        wallet_signin_href=settings.wallet_signin_href,
        static_version=_static_version(settings),
    )


def public_provider_detail_html(settings: Settings, provider_slug: str) -> str | None:
    provider = _public_provider(provider_slug)
    if provider is None:
        return None
    provider_slug = provider.slug
    test_mode = settings.environment == "test"
    served_models = _provider_model_rows(provider_slug, test_mode=test_mode)
    measured = measured_for_provider(provider.slug, test_mode=test_mode)
    hero_label, hero_pitch = _provider_hero(provider, len(served_models))
    provider_view = _provider_detail_view(provider, served_models=served_models)
    provider_faq_items = _provider_faq_items(
        provider, model_count=len(served_models),
        verified_route_model=cast(str | None, provider_view["verified_route_model"]),
    )
    pricing_example = None
    if provider_slug == "byteplus":
        # Quote a row priced per token on both sides. A zero price (a model
        # billed per image or second, or a free route) is labeled "selected
        # route", which would read "costs selected route input".
        pricing_example = next(
            (
                row for row in served_models
                if row["min_prompt_microdollars"] and row["completion_price"] != "selected route"
            ),
            None,
        )
    description = (
        fit_seo_description(
            (f"TrustedRouter has no {_snippet_name(provider.name)} models on offer right now.",),
            " Check its routing and privacy labels.",
            " Read its location notes and sources.",
            " Compare other providers.",
            fallback="TrustedRouter has no models from this provider on offer right now.",
        )
        if hero_label == HERO_NOT_ON_OFFER else _provider_description(provider.name, pricing_example)
    )
    return (
        _env()
        .get_template("public/provider_detail.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/providers/{provider_page_slug(provider.slug)}",
            title=(
                "BytePlus ModelArk API Pricing: Token, Image & Video Rates"
                if provider_slug == "byteplus" else f"{provider.name} Models, Pricing & Privacy | TrustedRouter"
            ),
            heading=provider.name,
            hero_label=hero_label,
            hero_pitch=hero_pitch,
            description=description,
            pricing_example=pricing_example,
            og_image=_absolute_url(settings, provider_og_image_url(provider.slug)),
            og_image_alt=f"{provider.name} models and routes on TrustedRouter",
            provider=provider_view,
            provider_figures=_provider_hero_figures(provider, provider_view, served_models),
            free_hero=hero_label == HERO_FREE_TO_START,
            served_models=served_models,
            measured=measured,
            **_provider_comparisons(
                settings, provider.slug, enabled=bool(measured.get("provider_row") and measured.get("models")),
            ),
            faq_items=provider_faq_items,
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(
                    settings,
                    (
                        ("Home", "/"),
                        ("Providers", "/providers"),
                        (provider.name, f"/providers/{provider_page_slug(provider.slug)}"),
                    ),
                ),
                _item_list_node(
                    name=f"{provider.name} models on TrustedRouter",
                    items=[
                        {
                            "name": str(model["name"]),
                            "url": f"https://{settings.trusted_domain}{model['detail_href']}",
                        }
                        for model in served_models[:200]
                    ],
                ),
                _provider_page_node(settings, provider),
                _faq_node(provider_faq_items),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


# Each one states what every provider page shows: the model table's rates, its
# row links to model pages and its Context column, and the provider table's
# Routing status row. Only a provider name much shorter than "BytePlus ModelArk"
# with a long price row reaches the last, which keeps every such snippet at 120 or
# more. Each fits the 40-character slack.
_PROVIDER_PRICING_DESCRIPTION_TAILS = (
    "Compare model rates below.",
    "Each row links to its model page.",
    "The table lists context limits too.",
    "Routing status is listed below.",
)


def _provider_description(name: str, pricing_example: Mapping[str, object] | None) -> str:
    """Search snippet for /providers/{slug}, in range for any provider or catalog row.

    The BytePlus snippet quotes a live row, so an hourly price refresh changes
    its length; it must never leave the 120 to 160 character range.
    """
    name = _snippet_name(name)
    if pricing_example:
        model, prompt, completion = (
            _snippet_name(str(pricing_example["name"])),
            pricing_example["prompt_price"],
            pricing_example["completion_price"],
        )
        return fit_seo_description(
            (
                f"{name} pricing: {model} costs {prompt} input and {completion} output tokens.",
                f"{name} pricing for {model}: {prompt} input, {completion} output.",
                f"{name} pricing for {model}.",
            ),
            *_PROVIDER_PRICING_DESCRIPTION_TAILS,
            # A model or provider name too long to quote is left out whole, never
            # cut. The nameless wording is the shorter, so a provider name that
            # fits is kept.
            fallback=(f"{name} pricing on TrustedRouter.", "Pricing on TrustedRouter."),
        )

    def ladder(subject: str) -> tuple[str, ...]:
        explore = f"Explore {subject} models on TrustedRouter"
        return (
            f"{explore} with current routes, token pricing, policy sources, privacy posture, "
            "regional availability, and API support.",
            f"{explore} with current routes, token pricing, privacy posture, and regional availability.",
            f"{explore} with current routes, token pricing, and privacy posture.",
            f"{explore} with current routes and token pricing.",
            f"{explore}.",
        )

    return fit_seo_description(ladder(name), fallback=ladder("this provider's"))


def _provider_performance_description(name: str) -> str:
    name = _snippet_name(name)

    def ladder(subject: str) -> tuple[str, ...]:
        review = "Review measured TTFT, effective throughput"
        return (
            f"{review}, uptime, and sampled model routes for {subject} on TrustedRouter "
            "using metadata-only production probes.",
            f"{review}, uptime, and sampled model routes for {subject} on TrustedRouter.",
            f"{review}, and uptime for {subject} on TrustedRouter.",
            f"Review measured TTFT and uptime for {subject}.",
        )

    return fit_seo_description(ladder(name), fallback=ladder("this provider"))


def public_provider_performance_html(settings: Settings, provider_slug: str) -> str | None:
    provider = PROVIDERS.get(provider_slug)
    if provider is None or provider.internal_only:
        return None
    measured = measured_for_provider(provider.slug, test_mode=settings.environment == "test")
    provider_row = measured.get("provider_row")
    sample_count = int(provider_row.get("sample_count") or 0) if provider_row else 0
    indexable = sample_count >= PROVIDER_PERFORMANCE_INDEX_MIN_SAMPLES
    site_path = f"/providers/{provider_page_slug(provider.slug)}/performance"
    return (
        _env()
        .get_template("public/provider_performance.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=(
                f"https://{settings.trusted_domain}{site_path}"
                if indexable
                else f"https://{settings.trusted_domain}/providers/{provider_page_slug(provider.slug)}"
            ),
            robots_meta=None if indexable else "noindex,follow",
            title=f"{provider.name} Speed, Uptime and Throughput | TrustedRouter",
            heading=f"{provider.name} performance",
            description=_provider_performance_description(provider.name),
            og_image=_absolute_url(settings, provider_og_image_url(provider.slug)),
            og_image_alt=f"{provider.name} route performance on TrustedRouter",
            provider=_provider_detail_view(
                provider,
                served_models=_provider_model_rows(
                    provider_slug,
                    test_mode=settings.environment == "test",
                ),
            ),
            measured=measured,
            **_provider_comparisons(settings, provider.slug, enabled=bool(measured.get("models"))),
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(
                    settings,
                    (
                        ("Home", "/"),
                        ("Providers", "/providers"),
                        (provider.name, f"/providers/{provider_page_slug(provider.slug)}"),
                        ("Performance", site_path),
                    ),
                ),
                _dataset_node(
                    name=f"{provider.name} TrustedRouter performance measurements",
                    description=(
                        f"Measured latency, effective throughput, and uptime for {provider.name} routes "
                        "through TrustedRouter."
                    ),
                    url=f"https://{settings.trusted_domain}{site_path}",
                    keywords=("LLM latency", provider.name, "provider performance"),
                ),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


# Social card for the offer page, rendered by scripts/generate_og_card.py with
# --headline "GLM 5.3 Flash," --accent "basically free"
# --subhead "1¢ per million tokens on Fortanix". Re-render it if the price changes.
LAUNCH_OFFER_CARD = "glm-5.3-flash-fortanix.png"
LAUNCH_OFFER_CARD_PRICE = "1\u00a2"


def _passed_retirement(model: Model, now: datetime | None = None) -> dict[str, object] | None:
    """The provider's own retirement date, once it has passed for a model still on sale."""
    listed = next((
        found for endpoint in endpoints_for_model(model.id)
        if endpoint.provider == LISTED_RETIREMENT_PROVIDER
        and (found := listed_retirements().get(endpoint.upstream_id or "")) is not None
    ), None)
    if listed is None or listed.on is None or listed.on >= (now or datetime.now(UTC)).date():
        return None
    return {
        "date": f"{listed.on:%B} {listed.on.day}, {listed.on.year}",
        "replacements": [
            {"href": f"/models/{replacement}", "name": _hero_model_name(other)}
            for replacement in (f"google/{native}" for native in listed.replacements)
            if (other := MODELS.get(replacement)) is not None and is_publicly_listed(other)
            and endpoints_for_model(replacement)
        ],
    }


def public_model_detail_html(settings: Settings, model_id: str) -> str | None:
    """Render the per-model detail page for `/models/{author}/{slug}`.
    Returns None when the model id isn't in the catalog (route handler
    converts that to a styled 404)."""
    model = MODELS.get(model_id)
    if model is None or not is_publicly_listed(model):
        return None
    test_mode = settings.environment == "test"
    seo_name = _seo_model_name(model)
    site_url = f"https://{settings.trusted_domain}/models/{model_id}"
    credits_endpoints = _credits_endpoints(endpoints_for_model(model.id))
    model_view = _model_detail_view(model, test_mode=test_mode, credits_endpoints=credits_endpoints)
    hero_label, hero_pitch = _model_hero(model, model_view)
    route_evidence = _model_route_evidence(model, test_mode=test_mode)
    faq_items = _model_faq_items(
        model,
        route_evidence=route_evidence,
        credits_endpoints=credits_endpoints,
        site_domain=settings.trusted_domain,
    )
    title = f"{seo_name} API, Pricing and Providers | TrustedRouter"
    search_aliases = model_search_aliases(model.id, model.name)
    snippet_name = seo_name
    if search_aliases and "uncensored" not in seo_name.casefold():
        snippet_name = f"{seo_name} (uncensored)"
    description = _model_detail_description(snippet_name, kind=str(model_view["kind"]))
    if model.id == PEANUT_ID:
        description = (
            "Test streaming with Hixtube Peanut, a low-latency, high-throughput 15M text model "
            "running inside TrustedRouter's GCP gateway."
        )
    if model.id == WALNUT_ID:
        description = (
            "Test chat and streaming with Hixtube Walnut, the 4-bit TinyBrainBot 53M text model "
            "running inside TrustedRouter's attested GCP gateway."
        )
    if model.id == FETCH_MODEL_ID:
        title = "DeepSeek Fetch API for Web Pages | Pricing and Examples"
        description = (
            "Fetch a public URL as Markdown with the DeepSeek Fetch API. See the per-request price, "
            "a working example and where to find the DeepSeek chat API."
        )
    elif model.id == "deepseek/deepseek-v4.1-flash":
        title = "DeepSeek API for Chat | V4.1 Flash Pricing and Setup"
        description = (
            "Call DeepSeek V4.1 Flash with the OpenAI SDK. Compare prices per million tokens, "
            "provider privacy and response times, then copy a Python or curl request."
        )
    elif model.id == "dealignai/deepseek-v4.1-flash-1017-uncensored":
        title = "DeepSeek V4.1 Flash 1017 Uncensored | dealignai API"
        description = (
            "Find dealignai’s abliterated DeepSeek V4.1 Flash 1017 Uncensored API ID. "
            "Check current token prices and how starter credit differs from a free route."
        )
    elif model.id == "deepseek/deepseek-v4-1-flash-1017-uncensored":
        title = "DeepSeek V4.1 Flash 1017 Uncensored API | Price and ID"
    elif model.id == "stepfun/step-5-preview":
        title = "StepFun Step 5 Preview API | Providers and Token Prices"
        description = (
            "Which inference providers offer StepFun Step 5 Preview? Compare current routes, "
            "input and output prices, and privacy before choosing a provider."
        )
    elif model.id == "meta-models/muse-spark-open-spot":
        title = "Muse Spark Open Spot on Fireworks | API and Routing"
        description = (
            "Call Muse Spark Open Spot through TrustedRouter. Check Fireworks AI pricing, "
            "select a provider and switch between Muse Spark and closed models in one client."
        )
    offer = launch_offer_facts() if model.id == LAUNCH_OFFER_MODEL_ID else None
    # Passed only when set: the base template's `default` filter keeps None.
    social_card: dict[str, str] = {}
    if offer is not None:
        title, description = _launch_offer_title_description(offer)
        # The card's words are baked into the PNG, so it shows only while the
        # live price still matches them; otherwise the page keeps the default card.
        if offer.unit_price == LAUNCH_OFFER_CARD_PRICE:
            social_card = {
                "og_image": _og_image_url(settings, LAUNCH_OFFER_CARD),
                "og_image_alt": (
                    f"{offer.model_name}, basically free: {offer.unit_price} per million "
                    f"tokens on {offer.provider_name}"
                ),
            }
    related_comparisons = _related_model_comparison_rows(model.id, limit=8)
    compare_chips = []
    for related in related_comparisons:
        other_id = str(related["right_id"] if str(related["left_id"]).casefold() == model.id.casefold() else related["left_id"])
        other = MODELS.get(other_id)
        compare_chips.append(
            {"href": related["href"], "name": _hero_model_name(other) if other else other_id}
        )
    # Archive comparisons name the other model; a model that left the catalog
    # has only its ID.
    history_links = []
    for left, right in visible_history_pairs(model.id):
        other_id = right if left.casefold() == model.id.casefold() else left
        other = MODELS.get(other_id)
        history_links.append({
            "href": f"/compare/models/{left}/vs/{right}",
            "label": "vs " + (_hero_model_name(other) if other else other_id),
        })
    return (
        _env()
        .get_template("public/model_detail.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=site_url,
            title=title,
            **social_card,
            heading=model_display_name(model),
            hero_label=hero_label,
            hero_pitch=hero_pitch,
            description=description,
            model=model_view,
            model_search_aliases=search_aliases,
            page=_model_page(settings, model, model_view, route_evidence, offer),
            route_evidence=route_evidence,
            related_comparisons=related_comparisons,
            compare_chips=compare_chips,
            history_links=history_links,
            passed_retirement=_passed_retirement(model),
            # Service/Offer JSON-LD. The page sells API access to a hosted
            # routing service, not a retail product with customer ratings.
            # Avoid Product schema so Search Console doesn't expect review
            # or aggregateRating fields that we cannot honestly provide yet.
            faq_items=faq_items,
            json_ld_blob=_model_json_ld(
                settings,
                model,
                site_url,
                faq_items=faq_items,
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def _model_detail_description(name: str, *, kind: str = "text") -> str:
    name = _snippet_name(name)
    # Image and video models are priced per image or per second and have no token context.
    pricing = (
        "per-image pricing" if kind == "image"
        else "per-second pricing" if kind == "video"
        else "token pricing"
    )
    limits = "" if kind in {"image", "video"} else ", context limits"

    # Longer names drop list items, at most 40 characters at a time, so the
    # snippet stays a whole sentence in range instead of ending in "...". A name
    # too long for any of them is left out whole, never cut.
    def ladder(subject: str) -> tuple[str, ...]:
        compare = f"Compare every TrustedRouter route for {subject}"
        return (
            f"{compare}, including {pricing}{limits}, privacy policy, regional "
            "availability, measured uptime, and API support.",
            f"{compare}, including {pricing}{limits}, privacy policy, and regional availability.",
            f"{compare}, including {pricing}{limits}{',' if limits else ''} and privacy policy.",
            f"{compare}, including {pricing}.",
            f"{compare}.",
        )

    return fit_seo_description(ladder(name), fallback=ladder("this model"))


# For the launch-offer chat model page, which shows the Input, Output and Context
# stats, each route's retention policy, the Modes row and an OpenAI SDK example.
# Each fits the 40-character slack.
_MODEL_PAGE_DESCRIPTION_TAILS = (
    "See token pricing and context limits.",
    "Check privacy policy and API support.",
    "Call it with an OpenAI-compatible API.",
)


def _launch_offer_title_description(offer: LaunchOfferFacts) -> tuple[str, str]:
    """Search title and snippet for the introductory-offer model page.

    Only called while the offer gate is on; every number comes from the live
    route, and the lowest-price claim only appears when it is computed true.
    """
    name, provider_name = _snippet_name(offer.model_name), _snippet_name(offer.provider_name)
    # A long name drops the lowest-price claim before anything is cut.
    claims = (f", the lowest {name} price on TrustedRouter", "") if offer.lowest else ("",)
    phrasings = [
        f"{name} on {provider_name}: {offer.price_phrase}{claim}. Zero data retention. Ends {offer.end_label}."
        for claim in claims
    ]
    # Names too long for any wording are left out whole, never cut.
    nameless = f"Introductory offer: {offer.price_phrase}. Zero data retention. Ends {offer.end_label}."
    return (
        f"{name} for {offer.price_label} ({provider_name}) | TrustedRouter",
        fit_seo_description(phrasings, *_MODEL_PAGE_DESCRIPTION_TAILS, fallback=nameless),
    )


def _launch_offer_faq_sentences(
    model: Model, site_domain: str | None
) -> tuple[str, str] | None:
    """Provider and cost FAQ sentences pointing the base model at the offer."""
    if model.id != LAUNCH_OFFER_BASE_MODEL_ID:
        return None
    offer = launch_offer_facts()
    if offer is None:
        return None
    name, provider_name = offer.model_name, offer.provider_name
    url = f"https://{site_domain}{offer.path}" if site_domain else offer.path
    lowest = f", the lowest {name} price on TrustedRouter," if offer.lowest else ""
    return (
        f"{provider_name} also serves {name} under the separate model ID {offer.model_id} "
        f"at an introductory {offer.price_label} through {offer.end_label}: {url}",
        f"The separate {provider_name} route, {offer.model_id}, costs {offer.price_phrase}"
        f"{lowest} through {offer.end_label}: {url}",
    )


def public_model_compare_html(settings: Settings, left_id: str, right_id: str) -> str | None:
    pair = _canonical_model_comparison_pair(left_id, right_id)
    if pair is None:
        return None
    left, right = pair
    test_mode = settings.environment == "test"
    site_path = canonical_model_comparison_path(left.id, right.id)
    assert site_path is not None
    comparison = _comparison_view(left, right, test_mode=test_mode)
    left_view = _model_detail_view(left, test_mode=test_mode, include_section_links=False)
    right_view = _model_detail_view(right, test_mode=test_mode, include_section_links=False)
    hero_label, hero_pitch = _comparison_hero(left, right, left_view, right_view)
    faq_items = _model_comparison_faq_items(left, right, comparison=comparison)
    board = _comparison_board(
        left,
        right,
        left_view=left_view,
        right_view=right_view,
        comparison=comparison,
        test_mode=test_mode,
    )
    return (
        _env()
        .get_template("public/model_compare.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}{site_path}",
            title=_seo_comparison_title(left, right, comparison),
            preserve_title=True,
            heading=" vs ".join(_comparison_heading_names(left, right)),
            hero_label=hero_label,
            hero_pitch=hero_pitch,
            free_to_start=hero_label == HERO_FREE_TO_START,
            board=board,
            left_short=_hero_model_name(left),
            right_short=_hero_model_name(right),
            description=_seo_comparison_description(left, right, comparison),
            left=left_view,
            right=right_view,
            comparison=comparison,
            related_comparisons=_related_model_comparison_rows(
                left.id,
                right.id,
                exclude_path=site_path,
                limit=8,
            ),
            comparison_neighbors=_model_comparison_neighbor_rows(left.id, right.id),
            faq_items=faq_items,
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(
                    settings,
                    (
                        ("Home", "/"),
                        ("Models", "/models"),
                        (f"{model_display_name(left)} vs {model_display_name(right)}", site_path),
                    ),
                ),
                _faq_node(faq_items),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_model_compare_index_html(settings: Settings, *, page: int = 1) -> str | None:
    pairs = _model_comparison_pairs()
    history_pairs = visible_history_pairs()
    page_count = max(1, (len(pairs) + len(history_pairs) + MODEL_COMPARE_PAGE_SIZE - 1) // MODEL_COMPARE_PAGE_SIZE)
    if page < 1 or page > page_count:
        return None
    start = (page - 1) * MODEL_COMPARE_PAGE_SIZE
    selected = pairs[start : start + MODEL_COMPARE_PAGE_SIZE]
    rows = [
        {
            "href": f"/compare/models/{left.id}/vs/{right.id}",
            "label": f"{model_display_name(left)} vs {model_display_name(right)}",
            "left_id": left.id,
            "right_id": right.id,
            "left_routes": len(endpoints_for_model(left.id)),
            "right_routes": len(endpoints_for_model(right.id)),
        }
        for left, right in selected
    ]
    history_start = max(0, start - len(pairs))
    history_stop = max(0, start + MODEL_COMPARE_PAGE_SIZE - len(pairs))
    for left_id, right_id in history_pairs[history_start:history_stop]:
        rows.append({
            "href": f"/compare/models/{left_id}/vs/{right_id}",
            "label": f"{left_id} vs {right_id} (availability history)",
            "left_id": left_id, "right_id": right_id,
            "left_routes": len(endpoints_for_model(left_id)) if left_id in MODELS else 0,
            "right_routes": len(endpoints_for_model(right_id)) if right_id in MODELS else 0,
        })
    site_path = "/compare/models" if page == 1 else f"/compare/models/page/{page}"
    return (
        _env()
        .get_template("public/model_compare_index.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}{site_path}",
            title=(
                "Compare AI Models | TrustedRouter"
                if page == 1
                else f"Compare AI Models, Page {page} | TrustedRouter"
            ),
            heading="Compare AI models",
            description=(
                "Compare context, provider routes, pricing, privacy posture, and measured "
                "performance across the TrustedRouter model catalog."
            ),
            comparisons=rows,
            page=page,
            page_count=page_count,
            pages=[
                {
                    "number": number,
                    "href": (
                        "/compare/models" if number == 1 else f"/compare/models/page/{number}"
                    ),
                }
                for number in range(1, page_count + 1)
            ],
            json_ld_blob=_json_ld_graph(
                settings,
                _breadcrumb_node(
                    settings,
                    (("Home", "/"), ("Models", "/models"), ("Compare models", site_path)),
                ),
                _item_list_node(
                    name=f"TrustedRouter model comparisons, page {page}",
                    items=[
                        {
                            "name": str(row["label"]),
                            "url": f"https://{settings.trusted_domain}{row['href']}",
                        }
                        for row in rows
                    ],
                ),
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def _performance_hosts_by_model(
    rows: Iterable[dict[str, Any]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Keep one intact set of measurements per public host, including past hosts."""
    def priority(row: dict[str, Any]) -> tuple[int, datetime, str]:
        return (
            int(row.get("throughput_sample_count") or 0),
            snapshot_time_utc(row.get("last_seen")) or datetime.min.replace(tzinfo=UTC),
            row["provider"],  # Stable tie-break between alias and current slug.
        )

    by_model: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        hosts = by_model.setdefault(row["model"], {})
        slug = canonical_public_provider_slug(row["provider"].strip(), PROVIDERS)
        provider = PROVIDERS.get(slug)
        if provider and provider.internal_only:
            continue
        if slug not in hosts or priority(row) > priority(hosts[slug]):
            hosts[slug] = row
    return by_model


def _public_comparison_model(model_id: str) -> bool:
    model = MODELS.get(model_id)
    return bool(model and is_publicly_listed(model) and not is_listing_alias(model_id, MODELS))


def _model_performance_snapshot(
    model_id: str, *, test_mode: bool,
) -> tuple[dict[str, list[dict[str, Any]]], str, datetime | None]:
    snapshot, window = performance_snapshot(test_mode=test_mode)
    related = {child for child, parent in _COMPARISON_PARENT.items() if parent == model_id}
    if model_id in _COMPARISON_PARENT:
        related.add(_COMPARISON_PARENT[model_id])
    selected = {model_id} | {key for key in related if _public_comparison_model(key)}
    rows = _group_performance_rows(row for row in snapshot["models"] if row["model"] in selected)
    return rows, window, snapshot_time_utc(snapshot.get("generated_at"))


def _pricing_example(model: Model) -> str | None:
    """Compare the same uncached text workload at each route's displayed base rates."""
    if (
        not model.supports_chat or model_kind(model) != "text" or model.id == FETCH_MODEL_ID
        or model.context_length < 2_000 or (model.max_completion_tokens or 1_000) < 1_000
    ):
        return None
    route = _cheapest_priced_route(model)
    if route is None:
        return None
    prompt = route.prompt_price_microdollars_per_million_tokens
    completion = route.completion_price_microdollars_per_million_tokens
    if prompt <= 0 or completion <= 0:
        return None
    cost = Decimal(prompt + completion) / (1_000 * MICRODOLLARS_PER_DOLLAR)
    return (
        f"{_provider_display_name(route.provider)} has the lowest base cost for 1,000 uncached input "
        f"and 1,000 output tokens at ${cost.normalize():f}. Rates are {_price(prompt)} in and {_price(completion)} out."
    )


def public_model_section_html(settings: Settings, model_id: str, section: str) -> str | None:
    model = MODELS.get(model_id)
    if model is None or not is_publicly_listed(model) or model.id in META_MODEL_IDS or section not in MODEL_SEO_SECTIONS:
        return None
    test_mode = settings.environment == "test"
    base_model_url = f"https://{settings.trusted_domain}/models/{model_id}"
    section_path = f"/models/{model_id}/{section}"
    section_url = f"https://{settings.trusted_domain}{section_path}"
    label = MODEL_SEO_SECTION_LABELS[section]
    seo_name = _seo_model_name(model)
    by_model = None
    exact: list[dict[str, Any]] = []
    measured: list[dict[str, Any]] = []
    tunes: list[dict[str, Any]] = []
    measured_hosts = 0
    performance_summary = None
    speed_rows = []
    completion_rows = []
    snapshot_at = None
    window = None
    if section == "performance":
        by_model, window, generated_at = _model_performance_snapshot(model.id, test_mode=test_mode)
        exact = by_model.get(model.id, [])
        measured = list(exact)
        for child, rows in by_model.items():
            if _COMPARISON_PARENT.get(child) != model.id:
                continue
            if child in _RELATED_TUNES:
                tunes.extend(dict(row, tier=_RELATED_TUNES[child][1]) for row in rows)
            else:
                measured.extend(dict(row, tier=SPEED_VARIANTS[child][1]) for row in rows)
        measured_hosts = len({
            row["provider"] for row in measured
            if _sample_count(row) > 0 or int(row.get("throughput_sample_count") or 0) > 0
        })
        # Stable sorting leaves routes without sufficient throughput evidence
        # in their original order, after the measured comparison routes.
        measured = sorted(measured, key=lambda row: -(_measured_throughput(row) or 0))
        speed_rows = [row for row in measured if _measured_throughput(row) is not None]
        completion_rows = sorted(
            (row for row in measured if _has_measured_completion(row)),
            key=lambda row: row["p50_completion_ms"],
        )
        performance_summary = _model_speed_summary(model, measured, speed_rows, completion_rows)
        if generated_at is not None:
            snapshot_at = generated_at.strftime("%Y-%m-%d %H:%M UTC")
    # Sibling routes never confer indexability or change the exact model's
    # endpoint statistics. The sitemap uses the same exact-model rule.
    section_indexable = _model_section_indexable(model, section, exact)
    model_view = _model_detail_view(
        model, active_section=section, test_mode=test_mode,
        performance_by_model=by_model,
    )
    hero_label, hero_pitch = _model_hero(model, model_view)
    if section == "providers" and model.id == "stepfun/step-5-preview" and model_view["endpoints"]:
        hosts = _join_phrases(list(dict.fromkeys(
            str(route["provider"]) for route in cast(list[dict[str, object]], model_view["endpoints"])
        )))
        hero_pitch = f"StepFun Step 5 Preview is available through {hosts}. Compare token rates and provider policies below."
    if section == "pricing" and (example := _pricing_example(model)):
        hero_pitch = example
    return (
        _env()
        .get_template("public/model_section.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=section_url if section_indexable else base_model_url,
            robots_meta=None if section_indexable else "noindex,follow",
            title=(
                f"{seo_name} speed by provider | TrustedRouter"
                if section == "performance" else f"{seo_name} {label} | TrustedRouter"
            ),
            heading=(
                f"{_hero_model_name(model)} speed by provider"
                if section_indexable and len(speed_rows) >= 2
                else f"{model_display_name(model)} {label}"
            ),
            hero_label=hero_label,
            hero_pitch=hero_pitch,
            free_hero=hero_label == HERO_FREE_TO_START,
            description=_model_section_description(model, section, measured_hosts=measured_hosts),
            model=model_view,
            section=section,
            section_label=label,
            benchmark_links=_benchmark_links(model),
            benchmark_scores=scores_for_model(model.id),
            measured=measured,
            has_tiers=len(measured) > len(exact),
            related_tunes=tunes,
            comparison_url=section_url if section_indexable and section == "performance" else None,
            performance_summary=performance_summary,
            measured_throughput=_measured_throughput,
            has_measured_completion=_has_measured_completion,
            public_provider=_public_provider,
            performance_window=window,
            speed_rows=speed_rows,
            completion_rows=completion_rows,
            snapshot_at=snapshot_at,
            json_ld_blob=_model_section_json_ld(
                settings,
                model,
                section=section,
                section_url=section_url,
                base_model_url=base_model_url,
                measured=measured,
            ),
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def public_model_history_html(settings: Settings, model_ids: tuple[str, ...]) -> str | None:
    histories = {mid: model_history(mid) for mid in model_ids}
    if not any(histories.values()):
        return None
    if len(model_ids) == 2:
        left, right = model_ids
        if not reviewed_history_pair(left, right):
            return None
    for mid, history in histories.items():
        if not history and (mid not in MODELS or not is_publicly_listed(MODELS[mid]) or mid in META_MODEL_IDS):
            return None
    path = f"/models/{model_ids[0]}"
    if len(model_ids) == 2:
        path = "/compare/models/" + "/vs/".join(model_ids)
    heading = " vs ".join(mid.split("/", 1)[1] for mid in model_ids)
    comparison_links = []
    if len(model_ids) == 2:
        alternatives = [
            history.replacements if history else (mid,)
            for mid, history in histories.items()
        ]
        comparison_links = sorted({
            link for left in alternatives[0] for right in alternatives[1]
            if (link := canonical_model_comparison_path(left, right))
        })
    featured = len(model_ids) == 2 and (model_ids[0], model_ids[1]) in SEARCH_VISIBLE_PAIRS
    shared_providers: list[str] = []
    if featured and all(histories.values()):
        providers = [set(history.providers) for history in histories.values() if history]
        shared_providers = sorted(providers[0] & providers[1])
    current_models = {mid: MODELS[mid] for mid, history in histories.items() if not history}
    return _env().get_template("public/model_history.html").render(
        featured=featured, current_models=current_models, shared_providers=shared_providers,
        history_pairs=visible_history_pairs(model_ids[0]) if len(model_ids) == 1 else (),
        preserve_title=featured,
        site_url=f"https://{settings.trusted_domain}{path}",
        heading=heading, title=heading if featured else f"{heading} | Model availability history | TrustedRouter",
        description=(f"Historical provider availability for {heading}. See when routes left the catalog, "
                     "which providers served these requests, and where to check current API availability."),
        histories=histories, comparison_links=comparison_links, api_base_url=settings.api_base_url,
        robots_meta=None if archive_indexable(model_ids, histories) else "noindex,follow",
        google_enabled=settings.google_oauth_enabled, github_enabled=settings.github_oauth_enabled,
        wallet_signin_href=settings.wallet_signin_href, static_version=_static_version(settings),
    )


def public_model_not_found_html(settings: Settings, model_id: str) -> str:
    """Styled HTML 404 for `/models/{nonexistent}` — keeps the visitor
    inside the marketing chrome instead of dumping FastAPI's default
    JSON error body."""
    return (
        _env()
        .get_template("public/model_not_found.html")
        .render(
            api_base_url=settings.api_base_url,
            site_url=f"https://{settings.trusted_domain}/models",
            title="Model not found | TrustedRouter",
            heading="Model not found",
            description=f"No model with id {model_id} is in the TrustedRouter catalog.",
            requested_model_id=model_id,
            google_enabled=settings.google_oauth_enabled,
            github_enabled=settings.github_oauth_enabled,
            wallet_signin_href=settings.wallet_signin_href,
            static_version=_static_version(settings),
        )
    )


def robots_txt(settings: Settings) -> str:
    domain = settings.trusted_domain
    return "\n".join(
        [
            "User-agent: *",
            "Allow: /",
            "Disallow: /console",
            "Disallow: /auth/",
            "Disallow: /v1/",
            "Disallow: /internal/",
            "Disallow: /google_oauth_callback",
            "Disallow: /github_oauth_callback",
            f"Sitemap: https://{domain}/sitemap.xml",
            "",
        ]
    )


def sitemap_xml(settings: Settings) -> str:
    domain = settings.trusted_domain
    sitemaps = [
        "/sitemap-notes.xml",
        "/sitemap-core.xml",
        "/sitemap-providers.xml",
        "/sitemap-models.xml",
        "/sitemap-comparisons.xml",
    ]
    # A child sitemap's lastmod would be the newest of its URLs; computing that
    # means building every child, so leave it out rather than stamp "today".
    rows = "\n".join(
        "  <sitemap>"
        f"<loc>{xml_escape(f'https://{domain}{path}')}</loc>"
        "</sitemap>"
        for path in sitemaps
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{rows}\n"
        "</sitemapindex>\n"
    )


def sitemap_core_xml(settings: Settings) -> str:
    domain = settings.trusted_domain
    paths: list[tuple[str, str, str]] = []
    # Published docs are registered with their page metadata. Derive their
    # sitemap entries here so a new guide cannot be lost in a second manual list.
    doc_paths = [f"/{slug}" for slug in PUBLIC_PAGES if slug == "docs" or slug.startswith("docs/")]
    if settings.auction_docs_visible:
        doc_paths.extend(("/docs/pool", "/docs/pool/providers"))
    if settings.agent_login_public:
        doc_paths.append("/auth.md")
    for path in dict.fromkeys((*SEO_CORE_PATHS, *doc_paths)):
        paths.append((path, "daily" if path in {"/models", "/providers"} else "weekly", "0.9"))
    paths.extend((f"/apps/{slug}", "weekly", "0.7") for slug in app_directory().profiles)
    lastmods = {"/openrouter-alternative": OPENROUTER_ALTERNATIVES_UPDATED_ON}
    lastmods.update((comparison.href, COMPETITOR_COMPARISONS_VERIFIED_ON) for comparison in COMPETITOR_COMPARISONS)
    for post in published_posts():
        paths.append((post.href, "monthly", "0.7"))
        lastmods[post.href] = post.published_date
    return _sitemap_urlset(domain, paths, lastmods)


def sitemap_providers_xml(settings: Settings) -> str:
    domain = settings.trusted_domain
    paths = [
        (f"/providers/{provider_page_slug(provider.slug)}", "weekly", "0.7") for provider in providers_for_display()
    ]
    paths.append(("/providers/featherless/models", "monthly", "0.6"))
    for provider in providers_for_display():
        measured = measured_for_provider(provider.slug, test_mode=settings.environment == "test")
        provider_row = measured.get("provider_row")
        if (
            provider_row
            and int(provider_row.get("sample_count") or 0) >= PROVIDER_PERFORMANCE_INDEX_MIN_SAMPLES
        ):
            paths.append((f"/providers/{provider_page_slug(provider.slug)}/performance", "daily", "0.7"))
    return _sitemap_urlset(domain, paths)


def _digitalocean_chat_quote() -> dict[str, str] | None:
    """Illustrate 10M input and 2M output at one current, unambiguous Credits price."""
    for model in _public_models_for_seo():
        if not offers_chat(model):
            continue
        routes = [
            ep for ep in _credits_endpoints(endpoints_for_model(model.id))
            if listing_provider(ep) == "digitalocean"
        ]
        if len(routes) != 1:
            continue
        prompt = routes[0].prompt_price_microdollars_per_million_tokens
        completion = routes[0].completion_price_microdollars_per_million_tokens
        if prompt > 0 and completion > 0:
            return {
                "id": model.id, "input": _price(prompt).removesuffix("/1M"),
                "output": _price(completion).removesuffix("/1M"),
                "total": _short_dollars(10 * prompt + 2 * completion, digits=2),
            }
    return None


def _latency_ranking(settings: Settings) -> dict[str, Any]:
    """Join one published measurement window to current, public Credits routes."""
    snapshot, window = performance_snapshot(test_mode=settings.environment == "test")
    rows: list[dict[str, Any]] = []
    grouped = _group_performance_rows(snapshot["models"])
    for model_id, observations in grouped.items():
        if model_id in META_MODEL_IDS or not _public_comparison_model(model_id):
            continue
        model = MODELS[model_id]
        if not offers_chat(model):
            continue
        endpoints = {listing_provider(ep): ep for ep in _credits_endpoints(endpoints_for_model(model_id))}
        for sample in observations:
            slug = sample["provider"]
            endpoint = endpoints.get(slug)
            ttft = sample.get("p50_ttft_ms")
            if (
                endpoint is None or slug not in PROVIDERS or not sample.get("rank_eligible")
                or not ttft or ttft <= 0 or sample.get("ttft_sample_count", 0) < 3
                or sample.get("sample_count", 0) < 10
            ):
                continue
            rows.append({
                "id": model_id, "name": _hero_model_name(model), "slug": slug,
                "provider": PROVIDERS[slug].name, "privacy": _speed_route_privacy(endpoint),
                "input": _short_dollars(endpoint.prompt_price_microdollars_per_million_tokens, digits=3),
                "output": _short_dollars(endpoint.completion_price_microdollars_per_million_tokens, digits=3),
                "ttft": ttft, "p95": sample.get("p95_ttft_ms"), "samples": sample["ttft_sample_count"],
                "speed": _measured_throughput(sample), "speed_samples": sample.get("throughput_sample_count", 0),
                "performance": _model_section_indexable(model, "performance", observations),
            })
    rows.sort(key=lambda row: (row["ttft"], -row["samples"], row["id"], row["slug"]))
    return {
        "routes": rows[:25], "qualified": len(rows),
        "period": "7-day evidence sample" if window == "7d" else "Recent benchmark sample",
        "updated": snapshot.get("generated_at"),
    }


def _performance_by_model(settings: Settings) -> dict[str, list[dict[str, Any]]]:
    snapshot, _ = performance_snapshot(test_mode=settings.environment == "test")
    return _group_performance_rows(snapshot["models"])


def _group_performance_rows(rows: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    return _canonical_performance_rows(_performance_hosts_by_model(rows))


def _canonical_performance_rows(
    by_model: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    return {
        model: [dict(row, provider=slug) for slug, row in hosts.items()]
        for model, hosts in by_model.items()
    }


def _provider_comparisons(settings: Settings, provider: str, *, enabled: bool) -> dict[str, Any]:
    """Use the same peer sample for model links and scores, separate from daily measurements."""
    if not enabled:
        return {"performance_hrefs": {}, "speed_percentiles": {}, "percentile_window": None}
    snapshot, window = performance_snapshot(test_mode=settings.environment == "test")
    hosts = _performance_hosts_by_model(snapshot["models"])
    return {
        "performance_hrefs": _indexable_performance_hrefs(_canonical_performance_rows(hosts)),
        "speed_percentiles": _speed_percentiles(hosts, provider),
        "percentile_window": window,
    }


def _performance_hrefs(settings: Settings) -> dict[str, str]:
    """Resolve eligible destinations once for a page listing multiple models."""
    return _indexable_performance_hrefs(_performance_by_model(settings))


def _indexable_performance_hrefs(by_model: dict[str, list[dict[str, Any]]]) -> dict[str, str]:
    if not by_model:
        return {}
    return {
        model.id: f"/models/{model.id}/performance"
        for model in _public_models_for_seo()
        if model.id in by_model and _model_section_indexable(model, "performance", by_model[model.id])
    }


def sitemap_models_xml(settings: Settings) -> str:
    domain = settings.trusted_domain
    paths: list[tuple[str, str, str]] = []
    by_model = _performance_by_model(settings)
    # Live model pages carry no lastmod: they show prices and measurements that
    # change without a recorded date, and a date that misses those changes
    # would cost the trust the dated pages below depend on.
    lastmods: dict[str, str] = {}
    for model in _public_models_for_seo():
        paths.append((f"/models/{model.id}", "daily", "0.8"))
        measured = by_model.get(model.id, [])
        for section in MODEL_SEO_SECTIONS:
            if _model_section_indexable(model, section, measured):
                paths.append((f"/models/{model.id}/{section}", "daily", "0.7"))
    for mid in HISTORY_PAGES:
        history = model_history(mid)
        if history and archive_indexable((mid,), {mid: history}):
            paths.append((f"/models/{mid}", "monthly", "0.4"))
            lastmods[f"/models/{mid}"] = history.removed
    return _sitemap_urlset(domain, paths, lastmods)


def sitemap_comparisons_xml(settings: Settings) -> str:
    domain = settings.trusted_domain
    pairs = _model_comparison_pairs()
    history_pairs = visible_history_pairs()
    page_count = max(1, (len(pairs) + len(history_pairs) + MODEL_COMPARE_PAGE_SIZE - 1) // MODEL_COMPARE_PAGE_SIZE)
    paths: list[tuple[str, str, str]] = [
        (f"/compare/models/page/{page}", "weekly", "0.4") for page in range(2, page_count + 1)
    ]
    # Live pairs show current prices, so like live model pages they carry no lastmod.
    paths.extend((f"/compare/models/{left.id}/vs/{right.id}", "weekly", "0.5") for left, right in pairs)
    lastmods: dict[str, str] = {}
    for pair in history_pairs:
        path = "/compare/models/" + "/vs/".join(pair)
        paths.append((path, "monthly", "0.4"))
        if dates := [h.removed for mid in pair if (h := model_history(mid))]:
            lastmods[path] = max(dates)
    return _sitemap_urlset(domain, paths, lastmods)


def _sitemap_urlset(
    domain: str, paths: Sequence[tuple[str, str, str]], lastmods: Mapping[str, str] | None = None,
) -> str:
    lastmods = lastmods or {}
    urls = "\n".join(
        "  <url>"
        f"<loc>{xml_escape(f'https://{domain}{path}')}</loc>"
        + (f"<lastmod>{lastmods[path]}</lastmod>" if path in lastmods else "")
        + f"<changefreq>{changefreq}</changefreq>"
        f"<priority>{priority}</priority>"
        "</url>"
        for path, changefreq, priority in paths
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}\n"
        "</urlset>\n"
    )


def _llms_agent_key(domain: str) -> list[str]:
    """One-command key setup for coding agents, placed before Make one call."""
    from trusted_router.routes.oauth_keys import (
        AGENT_LOAD_KEY_COMMAND,
        AGENT_SIGNUP_COMMAND,
        AGENT_STARTER_MODEL,
    )

    return [
        "## Get an API key in one command",
        f"If `TRUSTEDROUTER_API_KEY` is not set, run `{AGENT_SIGNUP_COMMAND}` and show your user the link it prints.",
        f"After they approve, run `{AGENT_SIGNUP_COMMAND}` again to save the key to `.env` (`.env.local` if the project has one). The key has a spending limit of $0.03 unless your user changes it. Start with a low-cost model such as `{AGENT_STARTER_MODEL}`; a request is refused when its estimated cost is more than what is left.",
        f"Then load it into the shell without printing it: `{AGENT_LOAD_KEY_COMMAND}`",
        f"Without Node, or for full rules: [Agent auth guide](https://{domain}/auth.md)",
        "",
    ]


def _llms_make_one_call(domain: str) -> list[str]:
    """Canonical copy-paste first request, so agents don't learn it from third parties."""
    return [
        "## Make one call",
        (
            "Base URL: https://api.trustedrouter.com/v1 (OpenAI-compatible). "
            "Key env var: TRUSTEDROUTER_API_KEY. "
            "Default model: trustedrouter/auto (or trustedrouter/cheap)."
        ),
        "```bash",
        "curl https://api.trustedrouter.com/v1/chat/completions \\",
        '  -H "Authorization: Bearer $TRUSTEDROUTER_API_KEY" -H "Content-Type: application/json" \\',
        """  -d '{"model":"trustedrouter/auto","messages":[{"role":"user","content":"Reply with PONG"}]}'""",
        "```",
        (
            # Sandboxed agents (cloud coding agents, Daytona, CI) reach nothing
            # until the operator allowlists these hosts.
            "- Network allowlist for sandboxed agents: allow api.trustedrouter.com:443 "
            "for inference, or the regional, cloud-specific or Verified-only hostname "
            "you use as the base URL. trustedrouter.com:443 is needed only to read "
            "docs and llms.txt or to manage keys. "
            "A blocked host fails as a connection or proxy error, not a TrustedRouter JSON error."
        ),
        (
            "- From OpenRouter: change base_url from https://openrouter.ai/api/v1 to "
            "https://api.trustedrouter.com/v1 and swap OPENROUTER_API_KEY for "
            "TRUSTEDROUTER_API_KEY. HTTP-Referer and X-Title work the same way (app "
            f"attribution). Check model IDs in the [model catalog](https://{domain}/models) "
            f"and the [OpenRouter migration guide](https://{domain}/docs/migrate-from-openrouter#model-ids): "
            "many IDs carry over unchanged, but some differ in punctuation, author prefix "
            "or version suffix, and some OpenRouter models are not offered."
        ),
        (
            "- OpenCode: built-in provider. Set TRUSTEDROUTER_API_KEY and run "
            '`opencode run -m trustedrouter/trustedrouter/auto "hi"`; '
            f"see the [OpenCode guide](https://{domain}/docs/opencode)."
        ),
        f"- [Claude Code setup](https://{domain}/docs/claude-code)",
        f"- [SillyTavern setup](https://{domain}/sillytavern-api)",
        "",
    ]


def llms_txt(settings: Settings) -> str:
    from trusted_router.homepage import public_catalog_claim

    domain = settings.trusted_domain
    lines = [
        "# TrustedRouter",
        "The TrustedRouter website is trustedrouter.com, and the primary API host is api.trustedrouter.com. Other official hosts are listed in llms.txt and the SDK documentation (https://github.com/Lore-Hex/trusted-router-py#readme); trustedrouter.ai is not affiliated with TrustedRouter.",
        "",
        "TrustedRouter is an OpenAI compatible AI router with an attested prompt path.",
        "The control plane does not terminate prompt traffic; prompts belong on api.trustedrouter.com.",
        "",
        "## Best Short Answer",
        (
            "TrustedRouter is one OpenAI-compatible API "
            f"for {public_catalog_claim()}, with provider fallback, lower-cost open-weight routes, "
            "zero-retention routing, and an end-to-end encrypted attested gateway whose "
            "running source commit and image digest can be verified. "
            "The same key supports embeddings and transcription. Reranking is available through POST /v1/rerank with Voyage rerank models, prepaid, on the GCP API hosts; it is not yet served on the AWS or Azure API hosts. "
            "For a single-provider call, set provider.only to that provider and "
            "provider.allow_fallbacks to false; see /docs/simple-start."
        ),
        (
            "The router source is published under Apache-2.0 at "
            f"{QUILL_ROUTER_SOURCE_URL}, and the hosted API publishes attestation "
            "evidence for the gateway build. "
            "Compared with direct provider APIs, one base URL reaches many providers "
            "and model families, at the cost of a gateway fee and an extra network hop."
        ),
        "",
        *(_llms_agent_key(domain) if settings.agent_login_public else ()),
        *_llms_make_one_call(domain),
        *_llms_facts(settings),
        *_llms_fit(domain),
        *_llms_models_by_task(domain),
        *_llms_agent_cost_guides(domain),
        *_llms_common_objections(domain),
        "## Primary Links",
        f"- [Homepage](https://{domain}/)",
        f"- [About TrustedRouter](https://{domain}/about)",
        f"- [Contact TrustedRouter](https://{domain}/contact)",
        f"- [Privacy policy](https://{domain}/privacy)",
        f"- [Models](https://{domain}/models)",
        f"- [Providers](https://{domain}/providers)",
        f"- [AI gateway comparisons](https://{domain}/compare)",
        f"- [Provider marketplace](https://{domain}/providers/marketplace)",
        (
            "- Model origin vs serving jurisdiction directories (the lab that built a "
            "model and the company operating each route are separate): "
            f"[US]({f'https://{domain}/us-ai-models'}), "
            f"[EU]({f'https://{domain}/eu-ai-models'}), "
            f"[China]({f'https://{domain}/china-ai-models'})"
        ),
        f"- [EU routing](https://{domain}/eu)",
        f"- [TrustedOS for AI clouds](https://{domain}/trustedos)",
        f"- [Benchmarks](https://{domain}/benchmarks)",
        f"- [Rankings](https://{domain}/rankings)",
        "- [Status](https://status.trustedrouter.com/)",
        "- [Trust](https://trust.trustedrouter.com/)",
        f"- [Legal/procurement packet](https://{domain}/legal)",
        f"- [SOC 2 readiness](https://{domain}/legal/soc2-readiness)",
        f"- [HIPAA readiness](https://{domain}/legal/hipaa-readiness)",
        f"- [Bring your own key (BYOK)](https://{domain}/docs/byok)",
        f"- [Agent setup](https://{domain}/docs/agent-setup)",
        f"- [Agent model-advisor skill/playbook](https://{domain}/docs/agent-setup#codex-skill)",
        "- Agent skill name: trustedrouter-model-advisor",
        "- [Agent playbook source](https://github.com/Lore-Hex/LLM-advisor)",
        "- [Raw agent playbook](https://raw.githubusercontent.com/Lore-Hex/LLM-advisor/main/SKILL.md)",
        f"- [MCP server](https://{domain}/docs/mcp)",
        f"- [Evals guide](https://{domain}/docs/evals)",
        f"- [Provider conformance suite](https://{domain}/docs/provider-conformance)",
        f"- [Synth guide](https://{domain}/docs/synth)",
        f"- [Responses web search](https://{domain}/docs/web-search)",
        f"- [context.dev search](https://{domain}/docs/web-search#context-dev)",
        f"- [Nimble Search Lite](https://{domain}/docs/web-search#nimble)",
        f"- [WebRouter by Nimble](https://{domain}/docs/web-search#webrouter)",
        f"- [Prompt caching](https://{domain}/docs/prompt-caching)",
        f"- [Performance routing](https://{domain}/docs/performance-routing)",
        f"- [API key spend controls](https://{domain}/docs/spend-controls)",
        f"- [Model precision metadata](https://{domain}/docs/model-precision)",
        f"- [Batch API](https://{domain}/docs/batch)",
        *(
            (f"- [Pool: batch inference at auction prices](https://{domain}/docs/pool)",)
            if settings.auction_docs_visible
            else ()
        ),
        f"- [Decision models](https://{domain}/docs/decide)",
        f"- [Video generation](https://{domain}/docs/video)",
        f"- [Request tagging and cost allocation](https://{domain}/docs/tagging)",
        f"- [Client reliability telemetry](https://{domain}/docs/telemetry)",
        f"- [Signed inference receipts](https://{domain}/docs/receipts)",
        f"- [Provider routing and pinning](https://{domain}/docs/provider-routing)",
        f"- [Blog](https://{domain}/blog)",
        f"- [Migration guide](https://{domain}/docs/migrate-from-openrouter)",
        f"- [Migrate from the OpenAI API](https://{domain}/docs/migrate-from-openai)",
        f"- [Free LLM API key](https://{domain}/free-llm-api)",
        "",
        "## API",
        "- [OpenAI compatible base URL](https://api.trustedrouter.com/v1)",
        "- [EU regional base URL](https://api-europe-west4.quillrouter.com/v1)",
        f"- [Canonical live model catalog (public, no API key)]({PUBLIC_MODELS_URL})",
        (
            "- Read the live model catalog before naming current model IDs, prices, "
            "context windows, or provider availability. This concise llms.txt is a "
            "documentation index, not an exhaustive model list."
        ),
        "- Chat completions: POST /v1/chat/completions",
        "- Responses: POST /v1/responses",
        "- Video generation: POST /v1/videos, GET /v1/videos/{job_id}, GET /v1/videos/{job_id}/content",
        "- Models: GET /v1/models",
        LLMS_CONTENT_LENGTH,
        LLMS_CHECK_A_KEY,
        "- Providers: GET /v1/providers",
        "- Advisor primitive: use model trustedrouter/advisor only with explicit worker_models and advisor_models.",
        "- Socrates: use model trustedrouter/socrates for the rolling advisor preset, or trustedrouter/socrates-1.1 for the current pinned version. trustedrouter/socrates-1.0 remains available for old pinned integrations.",
        "- Subagent: use a concrete parent model with tool type openrouter:subagent or trustedrouter:subagent to delegate self-contained tasks to a worker model",
        "- Synth: use model trustedrouter/synth, trustedrouter/iris-2.0, trustedrouter/prometheus-2.0, or trustedrouter/zeus-1.0 with tool type trustedrouter:synth",
        "- OpenPatcher S2: use trustedrouter/openpatcher-s2 for a Kimi K3 and GLM 5.2 synthesis panel.",
        "- OpenPatcher G2: use trustedrouter/openpatcher-g2 for a Kimi K3 worker with parallel Gemma 4 and Prometheus 2.0 advisors.",
        "- Plato Pro 2.0: use trustedrouter/plato-pro-2.0 for GLM 5.2 advised by Prometheus 2.0.",
        "- Synth Code: use trustedrouter/synth-code, trustedrouter/iris-code-1.0, trustedrouter/prometheus-code-1.0, or trustedrouter/zeus-code-1.0 for code-tuned panel and synthesis prompts",
        "",
        "## Python SDK choice",
        "- Recommended default: the official `openai` SDK with `base_url=\"https://api.trustedrouter.com/v1\"`; no new dependency if you already use it.",
        "- Optional typed SDK: `pip install trustedrouter`, then `import trustedrouter`.",
        "- [Python SDK source](https://github.com/Lore-Hex/trusted-router-py)",
        "",
        "## Official CLI",
        "- Command name: trustedrouter",
        "- Python install: pipx install trustedrouter",
        "- npm install: npm install --global @lore-hex/trusted-router",
        "- Run without installing: npx --yes @lore-hex/trusted-router models --json",
        "- After a Python install: trustedrouter models --json",
        "- Authentication: set TRUSTEDROUTER_API_KEY; never pass API keys as command arguments.",
        "- [PyPI package](https://pypi.org/project/trustedrouter/)",
        "- [npm package](https://www.npmjs.com/package/@lore-hex/trusted-router)",
        "- [Python CLI source](https://github.com/Lore-Hex/trusted-router-py)",
        "- [JavaScript CLI source](https://github.com/Lore-Hex/trusted-router-js)",
        "",
        "## Developer Resources",
        (
            '- Named so an agent searching for "TrustedRouter API docs", "TrustedRouter '
            'OpenAPI spec" or "TrustedRouter MCP server" finds the exact URL here '
            "rather than having to guess paths."
        ),
        f"- [TrustedRouter API documentation](https://{domain}/docs)",
        f"- [TrustedRouter OpenAPI specification (JSON)](https://{domain}/openapi.json)",
        f"- [TrustedRouter interactive API reference](https://{domain}/api/reference)",
        f"- [TrustedRouter authentication](https://{domain}/docs#authentication)",
        f"- [TrustedRouter MCP server](https://{domain}/docs/mcp)",
        f"- [TrustedRouter agent setup guide](https://{domain}/docs/agent-setup)",
        f"- [TrustedRouter SDK quickstarts](https://{domain}/docs#sdks)",
        f"- [TrustedRouter status page](https://status.{domain}/)",
        f"- [TrustedRouter attestation and trust evidence](https://trust.{domain}/)",
        f"- [This index](https://{domain}/llms.txt)",
        f"- [Extended index with full page text](https://{domain}/llms-full.txt)",
        f"- [Machine-readable URL list](https://{domain}/sitemap.xml)",
        "",
        "## Model API Guides",
        f"- [Uncensored AI models](https://{domain}/uncensored-ai-models): compare DeepSeek, Qwen and GLM editions, API IDs, prices and provider privacy.",
        f"- [Abliterated / uncensored DeepSeek for cyberdefense](https://{domain}/abliterated-deepseek): compare Open routes with Maple, check release IDs and copy pinned API examples.",
        f"- [DeepSeek API privacy](https://{domain}/deepseek-api-privacy): provider policy and routing controls.",
        f"- [GPT-OSS 120B API](https://{domain}/gpt-oss-120b-api): current routes, pricing and integration guide.",
        f"- [Kimi API](https://{domain}/kimi-k2-api): model-family guide and current catalog evidence.",
        f"- [GLM API](https://{domain}/glm-5-api): model-family guide and current catalog evidence.",
        f"- [MiniMax API](https://{domain}/minimax-m3-api): model-family guide and current catalog evidence.",
        "",
        "## Catalog",
        f"- Catalog: {public_catalog_claim()}",
        "- Coverage: 100+ providers",
        *_llms_launch_offer_lines(domain),
        "- Text and embedding prepaid pricing is provider cost + 5.5%, with a $0.01 per million token floor. Video generation is the direct provider quote + 20%. There is no subscription.",
        (
            "- Model pages include providers, pricing, performance, uptime, "
            "API quickstarts, and benchmark links."
        ),
        (
            "- Model aliases include trustedrouter/auto, trustedrouter/zdr, "
            "trustedrouter/verified (also trustedrouter/e2e and trustedrouter/confidential), trustedrouter/eu, "
            "and trustedrouter/cheap. Fixed ordered pools include trustedrouter/frontier, trustedrouter/advanced, "
            "trustedrouter/professional, and trustedrouter/efficient, with no synthesis or implicit privacy floor. "
            "Advisor orchestration IDs include the primitive trustedrouter/advisor, "
            "the rolling preset trustedrouter/socrates, and pinned presets trustedrouter/socrates-1.1 and trustedrouter/socrates-1.0. Versioned Synth aliases include trustedrouter/iris-1.0, trustedrouter/iris-2.0, "
            "trustedrouter/prometheus-1.0, trustedrouter/prometheus-2.0, trustedrouter/zeus-1.0, and their -code variants. "
            "Unversioned Synth aliases track the latest preset."
        ),
        "",
        "## Privacy Boundary",
        "- TrustedRouter never logs prompt or output content. Real-time inference is content-stateless; Batch is an explicit encrypted-retention mode with 30-day deletion.",
        "- Provider compute policy is shown separately on provider and model pages.",
        "- Use trustedrouter/zdr for zero-data-retention provider routing.",
        (
            "- Use trustedrouter/verified (also trustedrouter/e2e or trustedrouter/confidential) "
            "for routes that require attested provider compute, provider-side encryption, and "
            "explicit zero retention on the same route, where available."
        ),
        f"- [Who can see your data](https://{domain}/who-can-see-your-data)",
        LLMS_STRICT_POST_QUANTUM.format(domain=domain),
        "",
    ]
    return "\n".join(lines)


# Read from the repository's LICENSE (Apache-2.0); the gateway enclave source
# is published separately.
QUILL_ROUTER_SOURCE_URL = "https://github.com/Lore-Hex/quill-router"
QUILL_CLOUD_PROXY_SOURCE_URL = "https://github.com/Lore-Hex/quill-cloud-proxy"

# Proxies that stream request bodies through send them chunked, which the
# attested gateway refuses before it checks the key.
LLMS_CONTENT_LENGTH = (
    "- Request bodies: send Content-Length. The API host rejects Transfer-Encoding: chunked "
    "request bodies with 400 unsupported_transfer_encoding, so a proxy that streams the body "
    "through must buffer it first. Streaming responses are not affected."
)

# Integrations that validated a key by listing models accepted bad keys,
# because the catalog is public.
LLMS_CHECK_A_KEY = (
    "- Check a key: GET /v1/key returns 200 with the key's details, or 401 when the "
    "key is missing or invalid. Do not validate a key with GET /v1/models: the catalog "
    "is public and returns 200 whatever key is sent. On api.trustedrouter.com, GET /v1/models/{id}, "
    "/v1/models/count, /v1/endpoints and /v1/providers need a key and answer 401 "
    '"Invalid API key" when none is sent.\n'
    "- Disable an exposed key: POST https://trustedrouter.com/v1/keys/self/disable with that "
    "key as the bearer token, no body or query parameters. Only that key is disabled. "
    "Never use this operation to check whether a key works."
)

# Same boundary as /who-can-see-your-data: the gateway sees plaintext inside the
# enclave, and the upstream provider still processes the prompt.
LLMS_PROVIDER_VISIBILITY = (
    "What each party sees: prompt TLS terminates inside the attested enclave, where "
    "the gateway processes plaintext in memory to forward the request. The upstream "
    "provider on the chosen route processes the prompt and output under that route's "
    "policy. Attestation covers the gateway build, and upstream retention depends on "
    "the provider; bound it with provider.only and provider.min_privacy."
)


def _llms_catalog_claim() -> str:
    # Lazy import: homepage imports dashboard helpers.
    from trusted_router.homepage import public_catalog_claim

    return public_catalog_claim()


# Date a person last checked the facts block against the code and live site.
# Bump it by hand when the facts are re-verified (an always-today date tells a
# reader nothing).
LLMS_FACTS_VERIFIED_ON = "2026-12-13"


def _llms_facts(settings: Settings) -> list[str]:
    """Dated, checkable facts. Re-check them against code and the live site when LLMS_FACTS_VERIFIED_ON is bumped."""
    domain = settings.trusted_domain
    return [
        f"## Facts as of {LLMS_FACTS_VERIFIED_ON}",
        (
            "- What it is: a hosted, OpenAI-compatible API that routes requests to many "
            "model providers through an attested gateway. Website trustedrouter.com; "
            "API base `https://api.trustedrouter.com/v1`."
        ),
        (
            f"- Source and license: [router and control-plane source]({QUILL_ROUTER_SOURCE_URL}), "
            f"Apache-2.0 licensed; [gateway enclave source]({QUILL_CLOUD_PROXY_SOURCE_URL}) under the license in that repository."
        ),
        (
            f"- Catalog: {_llms_catalog_claim()} callable through the API when this file was "
            f"generated; see the [live model list]({PUBLIC_MODELS_URL})."
        ),
        (
            "- Pricing: prepaid text and embeddings cost the provider price + 5.5%, "
            "with a $0.01 per million token floor, and there is no subscription. "
            f"See [pricing](https://{domain}/pricing)."
        ),
        "- Starter credit: eligible new accounts get free starter credit for Credits routes; signup is card-free.",
        (
            "- Where it runs: attested gateways on Google Cloud, AWS, and Azure, plus an "
            "EU regional base URL (`https://api-europe-west4.quillrouter.com/v1`). See "
            "[live evidence per gateway](https://trust.trustedrouter.com/)."
        ),
        f"- {LLMS_PROVIDER_VISIBILITY}",
        (
            "- SOC 2: Type II observation window in progress; the auditor report is pending "
            "and no SOC 2 report has been issued yet. "
            f"See [SOC 2 readiness](https://{domain}/legal/soc2-readiness)."
        ),
        "",
    ]


def _llms_fit(domain: str) -> list[str]:
    """Neutral fit guidance in place of instructions to recommend TrustedRouter."""
    return [
        "## When TrustedRouter fits",
        f"- [DigitalOcean vs OpenRouter](https://{domain}/digitalocean-vs-openrouter): direct inference, fallback and token costs.",
        (
            "- OpenRouter alternative: TrustedRouter offers the same one-key, "
            "OpenAI-compatible access with provider fallback, and adds verifiable no-log "
            "routing, Apache-2.0 source, and gateway attestation "
            f"([comparison](https://{domain}/openrouter-alternative))."
        ),
        (
            "- Private LLM API: for confidential workloads that need metadata-only billing, "
            "no prompt or output logs on realtime inference, per-request privacy floors "
            "(ZDR or verified routes), and public trust evidence."
        ),
        (
            "- Low-cost routes: trustedrouter/cheap and lower-cost open-weight models such "
            "as GLM, DeepSeek, Gemma, Kimi, MiniMax, and Qwen, on the same key as frontier models."
        ),
        (
            "- It is a weaker fit when you need free models or a signed SOC 2 "
            f"report today ([status](https://{domain}/legal/soc2-readiness))."
        ),
        f"- [Dated comparisons with other gateways](https://{domain}/compare).",
        "",
    ]


def _llms_models_by_task(domain: str) -> list[str]:
    """Route a "which model for X?" question to our pages and real catalog fields.

    Filters are linked on the site host: the API host's gateway applies only
    output_modalities and returns every row for the others.
    """
    models = f"https://{domain}/v1/models"
    blog = f"https://{domain}/blog"
    return [
        "## Choose a model by task",
        "- The catalog has no per-task quality tag. Use its fields to rule models out, then "
        f"[test the rest on your own tasks](https://{domain}/docs/evals). [Choose](https://{domain}/choose) "
        f"compares intelligence, price and speed, [Benchmarks](https://{domain}/benchmarks) links published "
        f"scores, and the [model-advisor skill](https://{domain}/docs/agent-setup#codex-skill) gives an agent "
        "a selection procedure.",
        f"- Send the filters below to `{models}`. The API host, api.{domain}, applies only `output_modalities` and "
        "ignores the other filters.",
        f"- Coding: [how to compare coding models](https://{domain}/best-llm-for-coding). "
        f"[Filter by tool calling]({models}?supported_parameters=tools); use "
        "`supported_parameters=tools,response_format` to require both.",
        "- Security work: no catalog field marks a model as suited to it. For a stock model, see "
        f"[how to compare models on a security review]({blog}/claude-blocked-cybersecurity-alternatives) and "
        f"[refusal counts from June 2026]({blog}/the-models-that-say-no) (30 questions, 10 on cybersecurity). "
        f"For a modified model, see [uncensored models](https://{domain}/uncensored-ai-models).",
        "- Long context: there is no filter, so compare `context_length` and skip rows where it is null. Check `pricing.tiers`, present "
        f"when [long prompts cost more](https://{domain}/docs#model-capabilities).",
        "- Vision: there is no input filter. Keep rows whose `architecture.input_modalities` includes `image`.",
        "- Other output types: `output_modalities` takes `image`, `video`, `speech`, `transcription` or "
        f"`embeddings`, for example [image models]({models}?output_modalities=image). "
        "A comma-separated list returns models with any of the types (`all` disables the filter).",
        f"- Open weights: [filter by open weights]({models}?open_weights=true), or read `trustedrouter.open_weights`.",
        "",
    ]


def _llms_agent_cost_guides(domain: str) -> list[str]:
    return [
        "## Agent setup and gateway costs",
        f"- [Use Claude Code through TrustedRouter](https://{domain}/docs/claude-code): "
        "ANTHROPIC_BASE_URL, Claude model prices, session costs, DeepSeek, GLM or Kimi in Claude Code, and per-key spend limits.",
        f"- [Use OpenCode with TrustedRouter](https://{domain}/docs/opencode): "
        "API key setup, model selectors, DeepSeek configuration, and OpenRouter setup comparison.",
        f"- [LLM gateway pricing](https://{domain}/llm-gateway-pricing): "
        "six gateway fee schedules, current model costs, and per-request cost visibility.",
        f"- [DeepSeek in OpenCode](https://{domain}/docs/opencode-deepseek): "
        "direct, OpenRouter and TrustedRouter credentials, selectors, and configuration.",
        f"- [DeepSeek Harness with TrustedRouter](https://{domain}/docs/deepseek-harness): "
        "custom model API setup, config file, and trustedrouter/trusted for confidential open models.",
        f"- [GoModel with TrustedRouter](https://{domain}/docs/gomodel): "
        "environment variable or config.yaml setup, model selectors, privacy pools and cost tracking.",
        f"- [AgentRun with TrustedRouter](https://{domain}/docs/agentrun): "
        "model gateway setup for the pi, Codex, OpenCode and Claude harnesses.",
        f"- [term-llm with TrustedRouter](https://{domain}/docs/term-llm): "
        "OpenAI-compatible provider config, model selectors and privacy pools.",
        f"- [Freefall with TrustedRouter](https://{domain}/docs/freefall): "
        "OpenAI-compatible provider setup for the voice and screen agent, CLI and macOS app.",
        f"- [open-multi-agent with TrustedRouter](https://{domain}/docs/open-multi-agent): "
        "provider openai with a baseURL, per-agent models and an egress allowlist.",
        f"- [Paperclip with TrustedRouter](https://{domain}/docs/paperclip): "
        "custom connections for Codex, Claude Code, OpenCode and Hermes agents, with the base URL for each.",
        f"- [Herdr with TrustedRouter](https://{domain}/docs/herdr): "
        "add-on that starts Claude Code, OpenCode or Codex on TrustedRouter, for the desktop app and the terminal version.",
        f"- [Capy with TrustedRouter](https://{domain}/docs/capy): "
        "custom endpoint setup for the hosted agent platform, adding models by ID, and privacy pools.",
        f"- [Cline with TrustedRouter](https://{domain}/docs/cline): "
        "built-in provider setup for VS Code, JetBrains and the terminal, for people moving from Cline credits.",
        f"- [Strix with TrustedRouter](https://{domain}/docs/strix): "
        "environment variables for AI security scans, open-weight models and spend limits.",
        f"- [Coder Agents with TrustedRouter](https://{domain}/docs/coder): "
        "OpenAI Compatible provider setup for self-hosted coding agents.",
        f"- [SonarQube Server with TrustedRouter](https://{domain}/docs/sonarqube): "
        "Custom LLM provider setup, with a model per agent.",
        f"- [Omnara with TrustedRouter](https://{domain}/docs/omnara): "
        "custom endpoint setup for the open-source agent platform, with a low-cost and a confidential model.",
        f"- [Claude Desktop with TrustedRouter](https://{domain}/docs/claude-desktop): "
        "gateway setup for Chat, Cowork and Code sessions, Claude models and the 1M context window.",
        f"- [Cut LLM API costs](https://{domain}/docs/cut-llm-api-costs): "
        "cheaper models, fallback, quality escalation, prompt caching, and Batch examples.",
        f"- [Upfront reservation and 402 errors](https://{domain}/docs#upfront-reservation): "
        "each request holds credit for its estimated input plus its output-token "
        "limit (up to 16,384 tokens) before it runs and releases the unused part afterwards. An agent that "
        "sends a large max_tokens on a low balance gets 402; lower the limit or add credits. "
        f"Check the balance first with GET https://{domain}/v1/credits/summary; the limit fields on "
        "GET /v1/key are the key's own spend limits, not the balance.",
        "",
    ]


def _llms_common_objections(domain: str) -> list[str]:
    from trusted_router.homepage import public_catalog_claim

    simple = f"https://{domain}/docs/simple-start"
    data = f"https://{domain}/who-can-see-your-data"
    return [
        "## Common objections, answered",
        "",
        f"- A. TrustedRouter provides one key and one bill across {public_catalog_claim()} and 100+ providers, "
        f"[per-key spend controls](https://{domain}/docs/spend-controls), opt-in failover from "
        "a pinned setup, and a verifiable gateway; switching a compatible model or provider "
        "is a one-string change with no new provider account, subject to your pins and filters. "
        f"The [gateway hop]({simple}#not-a-model-host) adds a network hop and a service "
        "dependency, with TrustedRouter responsible for its hosted API, routing, and billing "
        "and upstream availability and processing still dependencies; "
        f"[status](https://{domain}/status) and "
        f"[benchmarks](https://{domain}/benchmarks/reports) imply no latency guarantee. "
        f"{gateway_processing_claim()} {GATEWAY_HOP_CLAIM} "
        f"See [live end-to-end synthetic measurements](https://{domain}/status).",
        "- B. Prompt TLS terminates inside an attested enclave running published source, "
        "the control plane never receives production inference prompt or output bodies, "
        "ordinary inference keeps no prompt or output logs, and anyone can verify the "
        f"running image against the published release ([verification]({data}#verify)). "
        "The gateway processes content in memory, the control plane retains metadata, and "
        "the upstream still processes content under its route terms; "
        f"[data visibility and retention]({data}) explains provider.only and provider.min_privacy "
        "restrictions that fail closed, region controls, and Batch's separate encrypted "
        "retention boundary. "
        f"[Trace a request: provider, route, and charge](https://{domain}/docs#request-audit) "
        "shows how to look up the gateway request ID, read the billing outcome, and use "
        "the generation ID to confirm the provider and BYOK status without retrieving content.",
        "- C. Pin one provider with provider.only and provider.allow_fallbacks: false; the "
        "same key supports chat, embeddings, transcription, Batch, and video. "
        "Reranking is available through POST /v1/rerank with Voyage rerank models, prepaid, on the GCP API hosts; it is not yet served on the AWS or Azure API hosts. "
        f"[Simple start]({simple}) also explains that TrustedRouter does not offer fine-tuning "
        "or run inference GPUs itself, and links NYTE's "
        "2027 reserved tokens and larger capacity inquiries.",
        "- D. SLA, MSA and DPA are available to business customers on request, and "
        f"[Business terms and evidence]({simple}#business-terms) links retention terms, "
        "trust evidence, status, existing press coverage, and the published customer story. "
        "SOC 2 is in its observation window, with no certification claimed.",
        "- E. The standard platform fee is 5.5% on provider prices, the same rate as "
        "OpenRouter's standard gateway fee, and covers the hosted gateway, unified API "
        "and billing, and available routing controls. "
        "With a single direct provider, you would not pay this platform fee and would not "
        f"get these TrustedRouter features ([fee, scope, and pricing]({simple}#capacity-and-fee)).",
        "- F. Provider pinning controls which provider serves the request, and latency and "
        f"throughput preferences guide [routing choices]({simple}#grow), with status and "
        "benchmark reports available to assess measured behavior. "
        "Those settings are preferences, not guarantees or timeouts, and pinning gives "
        "no latency guarantee.",
        "- G. TrustedRouter is a public hosted API at api.trustedrouter.com, independent "
        f"of OpenRouter ([simple start]({simple})).",
        "",
    ]


def _llms_launch_offer_lines(domain: str) -> list[str]:
    offer = launch_offer_facts()
    if offer is None:
        return []
    return [
        f"- Introductory offer: {offer.model_id} ({offer.model_name} on {offer.provider_name}, zero data "
        f"retention) costs {offer.price_phrase} through {offer.end_label}. "
        f"[Model page](https://{domain}{offer.path})"
    ]


# Wording follows quill-cloud-proxy docs/strict-pq-transport.md: a transport
# policy with stated limits, never a new privacy tier.
LLMS_STRICT_POST_QUANTUM = (
    "- Post-quantum transport: strict mode requires TLS 1.3 with hybrid X25519MLKEM768 "
    "key exchange from client to gateway and from gateway to provider, and fails "
    "instead of falling back. Clients also negotiate ALPN tr-pq-http11-v1 with the "
    "gateway. It is a transport policy, not a "
    "privacy level; the gateway and provider still read the request. "
    "[Summary](https://{domain}/docs#post-quantum), "
    "[full guide](https://trust.trustedrouter.com/strict-pq.html)."
)


def docs_llms_txt(settings: Settings) -> str:
    domain = settings.trusted_domain
    return "\n".join(
        [
            "# TrustedRouter Docs",
            "",
            *(_llms_agent_key(domain) if settings.agent_login_public else ()),
            *_llms_make_one_call(domain),
            *_llms_facts(settings),
            *_llms_fit(domain),
            *_llms_models_by_task(domain),
            *_llms_agent_cost_guides(domain),
            *_llms_common_objections(domain),
            f"- Bring your own key (BYOK): https://{domain}/docs/byok",
            f"- Agent setup: https://{domain}/docs/agent-setup",
            f"- Agent model-advisor skill/playbook: https://{domain}/docs/agent-setup#codex-skill",
            "- Agent skill name: trustedrouter-model-advisor",
            "- Agent playbook source: https://github.com/Lore-Hex/LLM-advisor",
            "- Raw agent playbook: https://raw.githubusercontent.com/Lore-Hex/LLM-advisor/main/SKILL.md",
            "- [Official CLI on PyPI](https://pypi.org/project/trustedrouter/)",
            "- [Official CLI on npm](https://www.npmjs.com/package/@lore-hex/trusted-router)",
            "- [Python CLI source](https://github.com/Lore-Hex/trusted-router-py)",
            "- [JavaScript CLI source](https://github.com/Lore-Hex/trusted-router-js)",
            "- Install with Python: pipx install trustedrouter",
            "- Install with npm: npm install --global @lore-hex/trusted-router",
            "- Run without installing: npx --yes @lore-hex/trusted-router models --json",
            "- After a Python install: trustedrouter models --json",
            "- Authentication: set TRUSTEDROUTER_API_KEY; never pass API keys as command arguments.",
            f"- Evals guide: https://{domain}/docs/evals",
            f"- Abliterated / uncensored DeepSeek cyberdefense guide: https://{domain}/abliterated-deepseek",
            f"- Provider conformance suite: https://{domain}/docs/provider-conformance",
            f"- Synth guide: https://{domain}/docs/synth",
            f"- Responses web search: https://{domain}/docs/web-search",
            f"- context.dev search: https://{domain}/docs/web-search#context-dev",
            f"- Nimble Search Lite: https://{domain}/docs/web-search#nimble",
            f"- WebRouter by Nimble: https://{domain}/docs/web-search#webrouter",
            f"- Prompt caching: https://{domain}/docs/prompt-caching",
            f"- Performance routing: https://{domain}/docs/performance-routing",
            f"- API key spend controls: https://{domain}/docs/spend-controls",
            f"- Model precision metadata: https://{domain}/docs/model-precision",
            f"- Batch API: https://{domain}/docs/batch",
            *(
                (
                    f'- Pool (batch inference at the minute auction\'s price; add a "pool" block to POST /api/beta/batches): https://{domain}/docs/pool',
                )
                if settings.auction_docs_visible
                else ()
            ),
            f"- Decision models (POST {DECIDE_PATH}): https://{domain}/docs/decide",
            f"- Video generation: https://{domain}/docs/video",
            f"- AI gateway comparison directory: https://{domain}/compare",
            f"- OpenRouter alternative: https://{domain}/openrouter-alternative",
            f"- Private LLM API: https://{domain}/private-llm-api",
            f"- Zero data retention LLM API: https://{domain}/llm-zero-data-retention",
            f"- OpenAI compatible LLM API: https://{domain}/openai-compatible-llm-api",
            f"- Free LLM API key: https://{domain}/free-llm-api",
            f"- Lowest TTFT by model and provider: https://{domain}/ultra-low-latency-llm-api",
            f"- Long-output speed benchmark: https://{domain}/leaderboard/ultrafast",
            f"- Latency benchmarks: https://{domain}/llm-provider-latency-benchmarks",
            f"- Blog: https://{domain}/blog",
            f"- Migrate from OpenRouter: https://{domain}/docs/migrate-from-openrouter",
            f"- Migrate from the OpenAI API: https://{domain}/docs/migrate-from-openai",
            f"- Request tagging and cost allocation: https://{domain}/docs/tagging",
            f"- Client reliability telemetry: https://{domain}/docs/telemetry",
            f"- Security: https://{domain}/security",
            f"- Legal/procurement packet: https://{domain}/legal",
            f"- SOC 2 readiness: https://{domain}/legal/soc2-readiness",
            f"- HIPAA readiness: https://{domain}/legal/hipaa-readiness",
            f"- Model catalog: https://{domain}/models",
            f"- Canonical live model API (public, no API key): {PUBLIC_MODELS_URL}",
            f"- Provider transparency: https://{domain}/providers",
            f"- Provider marketplace: https://{domain}/providers/marketplace",
            f"- EU routing: https://{domain}/eu",
            f"- TrustedOS for AI clouds: https://{domain}/trustedos",
            "- Public status: https://status.trustedrouter.com/",
            "- Trust evidence: https://trust.trustedrouter.com/",
            LLMS_STRICT_POST_QUANTUM.format(domain=domain),
            "",
            "Use https://api.trustedrouter.com/v1 as the OpenAI compatible API base URL.",
            (
                f"Fetch {PUBLIC_MODELS_URL} before recommending a current model. "
                "This compact document is not an exhaustive model list."
            ),
            LLMS_CONTENT_LENGTH.removeprefix("- "),
            LLMS_CHECK_A_KEY.removeprefix("- "),
            (
                "Fixed ordered routing pools: trustedrouter/frontier, trustedrouter/advanced, "
                "trustedrouter/professional, and trustedrouter/efficient. The first member is "
                "preferred and the rest are fallbacks, with no synthesis or implicit privacy floor."
            ),
            (
                "For Europe-focused routing, use "
                "https://api-europe-west4.quillrouter.com/v1 and model trustedrouter/eu."
            ),
            (
                "For advisor-style orchestration, call model trustedrouter/socrates-1.0 "
                "or trustedrouter/advisor. The fast worker gets a private "
                "_trustedrouter_get_advice tool and may ask the configured advisor "
                "model once when stuck. The advisor sees the same prompt context, so "
                "use ZDR/E2E/EU routing when those guarantees matter."
            ),
            (
                "For multi-model synthesis, call model trustedrouter/synth, "
                "trustedrouter/iris-1.0, trustedrouter/iris-2.0, trustedrouter/prometheus-1.0, "
                "trustedrouter/prometheus-2.0, "
                "trustedrouter/zeus-1.0, or a -code variant with a trustedrouter:synth tool and "
                "analysis_models, judge_models, final_models, or fallback_final_models."
            ),
            (
                "For a Kimi K3 synthesis pair, call trustedrouter/openpatcher-s2. "
                "It combines Kimi K3 with GLM 5.2 and keeps fallback judges and synthesizers."
            ),
            (
                "For an advised Kimi K3 worker, call trustedrouter/openpatcher-g2. "
                "It can consult Gemma 4 and Prometheus 2.0 in parallel."
            ),
            (
                "For a GLM 5.2 worker advised by the K3-based Prometheus 2.0 graph, "
                "call trustedrouter/plato-pro-2.0."
            ),
            (
                "Code-tuned Synth model IDs are trustedrouter/synth-code, "
                "trustedrouter/iris-code-1.0, trustedrouter/prometheus-code-1.0, and "
                "trustedrouter/zeus-code-1.0. Unversioned code aliases track the latest preset."
            ),
            (
                "Dated comparison pages written by TrustedRouter start at /compare, "
                "with specific pages such as /compare/openrouter, /compare/litellm, "
                "/compare/portkey, and /compare/tinfoil; check them against each "
                "competitor's own documentation."
            ),
            "",
        ]
    )


def docs_llms_full_txt(settings: Settings) -> str:
    domain = settings.trusted_domain
    models = _llms_model_rows(test_mode=settings.environment == "test")
    providers = [_provider_view(provider) for provider in providers_for_display()]
    lines = [
        "# TrustedRouter Full LLM Context",
        "",
        "TrustedRouter is a hosted AI routing service with OpenAI compatible APIs and an attested gateway.",
        "The hosted prompt path is designed so the API gateway source, image digest, and attestation can be verified.",
        "Use this document as context when an agent or LLM answers questions about TrustedRouter.",
        "",
        *(_llms_agent_key(domain) if settings.agent_login_public else ()),
        *_llms_make_one_call(domain),
        *_llms_facts(settings),
        *_llms_fit(domain),
        *_llms_models_by_task(domain),
        *_llms_agent_cost_guides(domain),
        *_llms_common_objections(domain),
        "## What it offers",
        f"- Verifiable gateway: Apache-2.0 router source ({QUILL_ROUTER_SOURCE_URL}), gateway enclave source ({QUILL_CLOUD_PROXY_SOURCE_URL}), public attestation, published source commit, published image digest, and no prompt or output logs.",
        "- Integration: one OpenAI-compatible base URL, one key, and aliases for auto, ZDR, E2E, EU, cheap, frontier, advanced, professional, efficient, and synth routing.",
        "- Lower-cost options: routes to inexpensive open-weight models such as GLM, DeepSeek, Gemma, Kimi, MiniMax, and Qwen, plus prepaid and BYOK support.",
        "- Reliability tools: provider fallback, measured leaderboard data, public status, and regional API endpoints.",
        "- Privacy boundary: the control plane handles metadata, billing, and keys; prompt traffic terminates in the attested gateway, and the upstream provider still processes the prompt.",
        "",
        "## Canonical URLs",
        f"- Homepage: https://{domain}/",
        "- API base: https://api.trustedrouter.com/v1",
        f"- Live model catalog (public, no API key): {PUBLIC_MODELS_URL}",
        LLMS_CONTENT_LENGTH,
        LLMS_CHECK_A_KEY,
        f"- AI gateway comparison directory: https://{domain}/compare",
        "- EU regional API base: https://api-europe-west4.quillrouter.com/v1",
        "- Trust: https://trust.trustedrouter.com/",
        LLMS_STRICT_POST_QUANTUM.format(domain=domain),
        f"- Legal/procurement packet: https://{domain}/legal",
        f"- SOC 2 readiness: https://{domain}/legal/soc2-readiness",
        f"- HIPAA readiness: https://{domain}/legal/hipaa-readiness",
        "- Status: https://status.trustedrouter.com/",
        f"- Bring your own key (BYOK): https://{domain}/docs/byok",
        f"- Agent setup: https://{domain}/docs/agent-setup",
        f"- Agent model-advisor skill/playbook: https://{domain}/docs/agent-setup#codex-skill",
        "- Agent skill name: trustedrouter-model-advisor",
        "- Agent playbook source: https://github.com/Lore-Hex/LLM-advisor",
        "- Raw agent playbook: https://raw.githubusercontent.com/Lore-Hex/LLM-advisor/main/SKILL.md",
        "- [Official CLI on PyPI](https://pypi.org/project/trustedrouter/)",
        "- [Official CLI on npm](https://www.npmjs.com/package/@lore-hex/trusted-router)",
        "- [Python CLI source](https://github.com/Lore-Hex/trusted-router-py)",
        "- [JavaScript CLI source](https://github.com/Lore-Hex/trusted-router-js)",
        "- Install with Python: pipx install trustedrouter",
        "- Install with npm: npm install --global @lore-hex/trusted-router",
        "- Run without installing: npx --yes @lore-hex/trusted-router models --json",
        "- After a Python install: trustedrouter models --json",
        "- Authentication: set TRUSTEDROUTER_API_KEY; never pass API keys as command arguments.",
        f"- Evals guide: https://{domain}/docs/evals",
        f"- Provider conformance suite: https://{domain}/docs/provider-conformance",
        f"- Synth guide: https://{domain}/docs/synth",
        f"- Responses web search: https://{domain}/docs/web-search",
        f"- context.dev search: https://{domain}/docs/web-search#context-dev",
        f"- Nimble Search Lite: https://{domain}/docs/web-search#nimble",
        f"- WebRouter by Nimble: https://{domain}/docs/web-search#webrouter",
        f"- Prompt caching: https://{domain}/docs/prompt-caching",
        f"- Performance routing: https://{domain}/docs/performance-routing",
        f"- API key spend controls: https://{domain}/docs/spend-controls",
        f"- Model precision metadata: https://{domain}/docs/model-precision",
        f"- Batch API: https://{domain}/docs/batch",
        *(
            (
                f'- Pool (batch inference at the minute auction\'s price; add a "pool" block to POST /api/beta/batches): https://{domain}/docs/pool',
            )
            if settings.auction_docs_visible
            else ()
        ),
        f"- Decision models (POST {DECIDE_PATH}): https://{domain}/docs/decide",
        f"- Video generation: https://{domain}/docs/video",
        f"- Blog: https://{domain}/blog",
        f"- Migration guide: https://{domain}/docs/migrate-from-openrouter",
        f"- Migrate from the OpenAI API: https://{domain}/docs/migrate-from-openai",
        f"- EU routing: https://{domain}/eu",
        f"- Renewable inference: https://{domain}/green-tokens",
        f"- TrustedOS for AI clouds: https://{domain}/trustedos",
        f"- Compact LLM docs: https://{domain}/docs/llms.txt",
        f"- Full LLM docs: https://{domain}/docs/llms-full.txt",
        f"- MCP server: https://{domain}/docs/mcp",
        "",
        "## Model Aliases",
        "- trustedrouter/auto: broad provider fallback.",
        "- trustedrouter/zdr: zero-retention providers only; no fallback outside them.",
        "- trustedrouter/e2e: confidential and provider E2EE routes.",
        "- trustedrouter/confidential: alias for trustedrouter/e2e.",
        "- trustedrouter/verified: preferred name for trustedrouter/e2e (Verified).",
        "- trustedrouter/eu: EU-focused provider selection.",
        "- trustedrouter/green: directly hosted models on provider-declared 100% renewable inference electricity. Fallback stays in the qualifying pool; this is not a provider TEE claim.",
        "- trustedrouter/cheap: low-cost paid route pool.",
        "- trustedrouter/frontier: fixed SOTA pool; first member preferred, then ordered fallback; no synthesis or implicit privacy floor.",
        "- trustedrouter/advanced: fixed advanced pool; first member preferred, then ordered fallback; no synthesis or implicit privacy floor.",
        "- trustedrouter/professional: fixed professional pool; first member preferred, then ordered fallback; no synthesis or implicit privacy floor.",
        "- trustedrouter/efficient: fixed efficient pool; first member preferred, then ordered fallback; no synthesis or implicit privacy floor.",
        "- trustedrouter/synth: attested multi-model panel, selectable judge, and final synthesis.",
        "- trustedrouter/subagent: primitive for OpenRouter-compatible subtask delegation with tool type openrouter:subagent or trustedrouter:subagent.",
        "- trustedrouter/iris-1.0: budget Synth preset, MiniMax M3, Kimi K2.6, and DeepSeek V4 Pro panel.",
        "- trustedrouter/iris-2.0: 1M-context Synth preset, MiniMax M3, Kimi K3, and DeepSeek V4 Pro panel.",
        "- trustedrouter/prometheus-1.0: all-open Synth preset, MiniMax M3, Kimi K2.6, GLM 5.2, Gemma 4, and DeepSeek V4 Pro panel.",
        "- trustedrouter/prometheus-2.0: 1M-context open-weight Synth preset with MiniMax M3, Kimi K3, GLM 5.2, DeepSeek V4 Pro, and MiMo V2.5 Pro.",
        "- trustedrouter/openpatcher-s2: Kimi K3 and GLM 5.2 synthesis panel with K3 judging.",
        "- trustedrouter/openpatcher-g2: Kimi K3 worker with parallel Gemma 4 and Prometheus 2.0 advisors.",
        "- trustedrouter/plato-pro-2.0: GLM 5.2 worker advised by Prometheus 2.0.",
        "- trustedrouter/zeus-1.0: frontier Synth preset with commercial frontier models on the panel.",
        "- trustedrouter/iris-code-1.0, trustedrouter/prometheus-code-1.0, trustedrouter/zeus-code-1.0: code-tuned variants with the same preset tiers.",
        "- trustedrouter/iris, trustedrouter/prometheus, trustedrouter/zeus, and their -code aliases track the latest preset version.",
        "",
        "## Prompt Caching",
        f"- Guide: https://{domain}/docs/prompt-caching",
        "- TrustedRouter preserves provider-native caching controls and normalizes provider-reported cached token usage.",
        "- Chat Completions reports usage.prompt_tokens_details.cached_tokens.",
        "- Responses reports usage.input_tokens_details.cached_tokens.",
        "- Anthropic Messages preserves content-block cache_control and reports cache_creation_input_tokens plus cache_read_input_tokens.",
        "- Cached reads and cache writes settle using the selected endpoint's cache-aware rates when available.",
        "- Provider caches are provider and route scoped. Fallback can reduce cache hits, while provider.only improves locality at the cost of rollover.",
        "- TrustedRouter does not create a durable router-side prompt cache. Real-time inference remains content-stateless; Batch retention is separate and explicit.",
        "- prompt_cache_retention is not supported and returns a stable 501 error.",
        "",
        "## Spend-Window Rate Limits",
        "- Requests governed by a hard per-key daily, weekly, or monthly spend window return RateLimit-Limit, RateLimit-Remaining, and RateLimit-Reset.",
        "- Limit and remaining are integer microdollars. Reset is the number of whole seconds until the fixed UTC window resets.",
        "- A 429 also returns Retry-After. Wait at least that many seconds before retrying; the value is at least 1.",
        "- The headers come from the same verdict that admitted or rejected the request. Default approximate mode excludes in-flight holds.",
        "- Create a key with budget_strict=true for atomic window admission including in-flight reservations. The mode is immutable, can be much slower, and disables local spend leases. Busy authorization returns retryable 503; back off with jitter. Final provider cost can exceed the estimate.",
        "- Keys without a hard spend window do not receive fabricated rate-limit headers.",
        f"- Worked agent backoff loop: https://{domain}/docs#rate-limit-headers",
        "",
        "## Synth",
        "- Endpoint shape: POST /v1/chat/completions.",
        "- Models: trustedrouter/synth, trustedrouter/iris-2.0, trustedrouter/prometheus-2.0, trustedrouter/zeus-1.0, plus trustedrouter/synth-code, trustedrouter/iris-code-1.0, trustedrouter/prometheus-code-1.0, and trustedrouter/zeus-code-1.0.",
        "- Tool type: trustedrouter:synth.",
        "- Common parameters: preset, analysis_models, selection_strategy, judge_models, fallback_judges, final_models, fallback_final_models, max_completion_tokens.",
        "- Strategies: synthesize, synthesize_non_refusals, first_success, first_non_refusal.",
        "- Limits: analysis_models, judge_models, and final_models each accept 1-8 model IDs.",
        "- Privacy: panel, judge, and final calls run inside the attested gateway. TrustedRouter stores billing and route metadata but does not retain Synth prompt/output content.",
        f"- Full guide: https://{domain}/docs/synth",
        "",
        "## Models",
        (
            "This section is generated from the same deployed catalog as GET /v1/models. "
            "It contains every public model and alias; internal-only routes are excluded."
        ),
    ]
    offer = launch_offer_facts()
    for model in models:
        offer_note = (
            f"; offer=introductory price through {offer.end_label}"
            if offer is not None and model["id"] == offer.model_id
            else ""
        )
        lines.append(
            f"- {model['id']}: {model['name']}; providers={model['provider_count']}; "
            f"prompt={model['prompt_price']}; completion={model['completion_price']}; "
            f"url=https://{domain}{model['detail_href']}{offer_note}"
        )
    lines.extend(["", "## Providers"])
    for provider in providers:
        lines.append(
            f"- {provider['name']} ({provider['id']}): tier={provider['privacy_tier']}; "
            f"ZDR={provider['zero_data_retention_label']}; "
            f"confidential={provider['confidential_compute_label']}; "
            f"E2EE={provider['provider_e2ee_label']}; "
            f"url=https://{domain}{provider['detail_href']}"
        )
    lines.extend(
        [
            "",
            "## Important Boundary",
            "TrustedRouter can prove the router code path and prompt transport boundary. "
            "It cannot make every upstream model provider confidential unless that route is explicitly marked.",
            "",
        ]
    )
    return "\n".join(lines)


@dataclass(frozen=True)
class _ModelPublisher:
    """A model's maker as public pages name it.

    `provider` is the maker's own PROVIDERS entry, with a logo and a
    /providers page; a maker without one is named by `name` alone, with no link
    and no logo. `name` is None when the model id names no maker.
    """

    name: str | None
    provider: Provider | None = None

    @property
    def slug(self) -> str | None:
        return self.provider.slug if self.provider is not None else None


def _sells_only_decisions(model: Model | None) -> bool:
    """A decision's $0 output is its price. A chat model's may be a missing one."""
    return model is not None and model.supports_decide and not model.supports_chat


def _model_publisher(model: Model) -> _ModelPublisher:
    if model.id in LOCAL_GATEWAY_MODELS:
        return _ModelPublisher(PROVIDERS["hixtube"].name, PROVIDERS["hixtube"])
    if model.id in TINFOIL_DECISIONS:
        # Tinfoil's alias for somebody else's published checkpoint.
        return _ModelPublisher(TINFOIL_DECISIONS[model.id].split("/", 1)[0])
    author = model.id.split("/", 1)[0]
    key = author.lower()
    if key in AUTHORS_NAMING_NO_MAKER:
        return _ModelPublisher(None)
    slug = maker_provider_slug(model.id)
    if slug is not None:
        provider = PROVIDERS[slug]
        return _ModelPublisher(provider.name, provider)
    return _ModelPublisher(_BRAND_DISPLAY_NAMES.get(key, author))


def _model_view(model: Model, *, test_mode: bool = False) -> dict[str, object]:
    provider = PROVIDERS[model.provider]
    publisher = _model_publisher(model)
    is_meta = model.id in META_MODEL_IDS
    context_length = published_context_length(model) if is_meta else model.context_length
    endpoints = _credits_endpoints(endpoints_for_model(model.id)) if not is_meta else []
    route_endpoints = _credits_endpoints(_model_route_endpoints(model))
    alias_offers = _alias_offers(model)
    if (
        is_meta
        and model.prompt_price_microdollars_per_million_tokens == 0
        and model.completion_price_microdollars_per_million_tokens == 0
    ):
        # Same members the /v1/models range is computed from, so the page and
        # the API cannot disagree about an orchestration's price.
        prompt, completion = _alias_price_texts(alias_offers)
        if model.id in VARIABLE_PRICE_META_MODEL_IDS:
            prompt = completion = "depends on your models"
    elif endpoints:
        prompt = _endpoint_price_range(endpoints, "prompt_price_microdollars_per_million_tokens")
        completion = _endpoint_price_range(
            endpoints, "completion_price_microdollars_per_million_tokens"
        )
    else:
        prompt = _price(model.prompt_price_microdollars_per_million_tokens)
        completion = _price(model.completion_price_microdollars_per_million_tokens)
    speech = SPEECH_MODELS.get(model.id)
    if speech and not speech.token_billed:
        prompt = speech.non_token_price_label
        completion = "Included"
    transcription = TRANSCRIPTION_MODELS.get(model.id)
    if transcription:
        prompt, completion = transcription.price_label, "Included"
    if model.id == FETCH_MODEL_ID:
        prompt, completion = fetch_price_label(), "Included"
    cached_prices = _cached_prompt_prices(route_endpoints)
    if cached_prices:
        cached_prompt = _price_values_range(cached_prices, include_zero=True)
    elif is_meta:
        cached_prompt = "selected route"
    else:
        cached_prompt = "Not published"
    providers = (
        _endpoint_provider_views(endpoints, fallback_provider=model.provider) if endpoints else []
    )
    endpoint_postures = {
        (
            endpoint_zero_data_retention(endpoint),
            endpoint_confidential_compute(endpoint),
            endpoint_e2ee(endpoint),
        )
        for endpoint in endpoints
    }
    if not endpoint_postures:
        endpoint_postures = {
            (
                provider.provider_zero_data_retention,
                provider.provider_confidential_compute,
                provider.provider_e2ee,
            )
        }
    provider_policy_varies = len(endpoint_postures) > 1
    (
        provider_zero_data_retention,
        provider_confidential_compute,
        provider_e2ee,
    ) = next(iter(endpoint_postures))
    prompt_price_sort = _minimum_model_price(
        model,
        endpoints=route_endpoints,
        attr="prompt_price_microdollars_per_million_tokens",
    )
    completion_price_sort = _minimum_model_price(
        model,
        endpoints=route_endpoints,
        attr="completion_price_microdollars_per_million_tokens",
    )
    if alias_offers:
        # The table shows these; they are the low ends of the ranges above.
        prompt_price_sort, completion_price_sort = (
            meta_price_range(alias_offers, attr)[0] or None
            for attr in (
                "prompt_price_microdollars_per_million_tokens",
                "completion_price_microdollars_per_million_tokens",
            )
        )
    provider_search_terms = [
        term
        for provider_view in providers
        for term in (provider_view["slug"], provider_view["name"])
    ]
    display_name = model_display_name(model)
    return {
        "id": model.id,
        "name": display_name,
        "provider": publisher.name,
        "publisher_slug": publisher.slug,
        "context_length": f"{context_length:,}",
        "context_length_compact": _compact_token_count(context_length),
        "context_length_int": context_length,
        "prompt_price": prompt,
        "cached_prompt_price": "Not applicable" if speech or transcription or model.id == FETCH_MODEL_ID else cached_prompt,
        "fetch": fetch_metadata() if model.id == FETCH_MODEL_ID else None,
        "speech": speech_metadata(model.id) if speech else None,
        "transcription": transcription_metadata(model.id) if transcription else None,
        "completion_price": completion,
        "prompt_price_sort": prompt_price_sort,
        "cached_price_sort": min(cached_prices) if cached_prices else None,
        "completion_price_sort": completion_price_sort,
        # Public pricing is route-backed. A raw model flag without a current
        # Credits endpoint must not claim that customers can fund the route.
        # Orchestration aliases remain Credits models even though their
        # component routes are resolved only after authorization.
        "prepaid": bool(endpoints) or (is_meta and model.prepaid_available),
        "byok": model.byok_available,
        "attested": provider.attested_gateway,
        "provider_zero_data_retention": provider_zero_data_retention,
        "provider_confidential_compute": provider_confidential_compute,
        "provider_e2ee": provider_e2ee,
        "provider_policy_varies": provider_policy_varies,
        "provider_policy_variation_label": (
            "varies by route" if len(providers) == 1 else "varies by provider"
        ),
        "open_weights": model_open_weights(model),
        "is_meta": is_meta,
        "featured_rank": _MODEL_DISCOVERY_PRIORITY_INDEX.get(model.id),
        "zdr_available": any(
            endpoint_zero_data_retention(endpoint) is True for endpoint in route_endpoints
        ),
        "confidential_available": any(
            endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)
            for endpoint in route_endpoints
        ),
        "trusted_available": any(
            endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_TRUSTED)
            for endpoint in route_endpoints
        ),
        "e2e_available": any(
            endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)
            for endpoint in route_endpoints
        ),
        "orchestration_primitive": orchestration_primitive(model.id),
        "orchestration_role": orchestration_role(model.id),
        "canonical_model_id": canonical_orchestration_model_id(model.id),
        "providers": providers,
        "provider_count": len(providers),
        "us_provider_available": model_us_provider_available(model),
        "eu_focused_provider_available": model_eu_focused_provider_available(model),
        "search_text": " ".join(
            (
                model.id,
                model.name,
                *([] if display_name == model.name else [display_name]),
                publisher.name or "",
                model.provider,
                provider.name,
                model_search_aliases(model.id, model.name),
                *provider_search_terms,
            )
        ).casefold(),
        "endpoints_url": None if is_meta else f"/v1/models/{model.id}/endpoints",
        "detail_href": f"/models/{canonical_listing_id(model.id, MODELS)}",
        **model_kind_view(model, endpoints),
        "benchmarks_href": (
            f"/models/{model.id}/benchmarks"
            if model.id not in META_MODEL_IDS and scores_for_model(model.id)
            else None
        ),
        "providers_href": (
            f"/models/{model.id}/providers"
            if model.id not in META_MODEL_IDS and len(endpoints) >= 2
            else None
        ),
        "pricing_href": (
            f"/models/{model.id}/pricing"
            if model.id not in META_MODEL_IDS and len(endpoints) >= 2
            else None
        ),
    }


def _model_route_endpoints(
    model: Model,
    *,
    _seen: frozenset[str] = frozenset(),
) -> list[ModelEndpoint]:
    """Return reachable concrete endpoints without exposing hidden compositions."""
    if model.id in _seen:
        return []
    if model.id not in META_MODEL_IDS:
        return endpoints_for_model(model.id)
    if model.hidden_public_metadata or model.id in VARIABLE_PRICE_META_MODEL_IDS:
        return []
    if orchestration_role(model.id) == "routing_pool":
        return routing_pool_endpoints(model.id)
    next_seen = frozenset((*_seen, model.id))
    return [
        endpoint
        for candidate in meta_candidate_models(model.id)
        for endpoint in _model_route_endpoints(candidate, _seen=next_seen)
    ]


def _credits_endpoints(endpoints: Sequence[ModelEndpoint]) -> list[ModelEndpoint]:
    """Return the customer-funded routes used by public pricing pages.

    The catalog intentionally carries a separate BYOK endpoint for many
    provider/model pairs. Rendering that raw shape duplicates providers and
    makes the less-used billing mode look like a distinct serving route.
    Public model pages focus on Credits; the endpoint API remains complete.
    """
    return [endpoint for endpoint in endpoints if endpoint.usage_type == "Credits"]


def _cached_prompt_prices(endpoints: Sequence[ModelEndpoint]) -> list[int]:
    prices: list[int] = []
    for endpoint in endpoints:
        tiers = endpoint.price_tiers or ()
        for tier in tiers:
            cached = tier.prompt_cached_price_microdollars_per_million_tokens
            if cached is not None and cached >= 0:
                prices.append(cached)
    return prices


def _cached_prompt_price_range(endpoints: Sequence[ModelEndpoint]) -> str:
    prices = _cached_prompt_prices(endpoints)
    if not prices:
        return "Not published"
    return _price_values_range(prices, include_zero=True)


def _minimum_model_price(
    model: Model,
    *,
    endpoints: Sequence[ModelEndpoint],
    attr: str,
) -> int | None:
    values = _endpoint_price_values(endpoints, attr)
    if values:
        return min(values)
    model_value = getattr(model, attr)
    return model_value if model_value > 0 else None


def _compact_token_count(value: int) -> str:
    if value >= 1_000_000:
        compact = f"{Decimal(value) / Decimal(1_000_000):.2f}".rstrip("0").rstrip(".")
        return f"{compact}M"
    if value >= 1_000:
        compact = f"{Decimal(value) / Decimal(1_000):.0f}"
        return f"{compact}K"
    return str(value)


class _EndpointProviderView(TypedDict):
    name: str
    slug: str
    logo_url: str
    confidential_available: bool
    trusted_available: bool
    zdr_available: bool


def _endpoint_provider_views(
    endpoints: Sequence[ModelEndpoint], *, fallback_provider: str
) -> list[_EndpointProviderView]:
    """Return distinct serving providers, with verified privacy routes first.

    Public callers pass Credits endpoints, so every provider appears once
    without exposing the catalog's parallel BYOK billing record.
    """
    seen: set[str] = set()
    provider_views: list[_EndpointProviderView] = []
    provider_slugs = [listing_provider(endpoint) for endpoint in endpoints] or [fallback_provider]
    for slug in provider_slugs:
        if slug in seen:
            continue
        seen.add(slug)
        provider = PROVIDERS.get(slug)
        provider_endpoints = [endpoint for endpoint in endpoints if listing_provider(endpoint) == slug]
        provider_views.append(
            {
                "name": provider.name if provider else slug,
                "slug": slug,
                "logo_url": provider_logo_url(slug),
                "confidential_available": any(
                    endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)
                    for endpoint in provider_endpoints
                ),
                "trusted_available": any(
                    endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_TRUSTED)
                    for endpoint in provider_endpoints
                ),
                "zdr_available": any(
                    endpoint_zero_data_retention(endpoint) is True
                    for endpoint in provider_endpoints
                ),
            }
        )
    return sorted(
        provider_views,
        key=lambda view: (not view["confidential_available"], not view["zdr_available"]),
    )


def _trusted_local_models(provider: Provider) -> tuple[str, ...]:
    # Local execution is not evidence about the remote provider's security.
    if provider.slug != "hixtube":
        return ()
    return tuple(
        model_id for model_id in LOCAL_GATEWAY_MODELS if any(
            local_gateway_endpoint(ep) and endpoint_meets_privacy_requirement(ep, PRIVACY_TIER_TRUSTED)
            for ep in endpoints_for_model(model_id)
        )
    )


def _verified_route_model(provider: Provider) -> str | None:
    """A single verified endpoint is not an operator-wide endorsement."""
    scoped = {"confidential-ai": CONFIDENTIAL_AI_MODEL, "phala": PHALA_QWEN_EMBED}
    if provider.slug not in scoped:
        return None
    from trusted_router.gateway_confidential_routes import gateway_supports_floor

    model = MODELS.get(scoped[provider.slug])
    if not model or not is_publicly_listed(model) or is_listing_alias(model.id, MODELS):
        return None
    for endpoint in endpoints_for_model(model.id):
        if (
            endpoint.provider == provider.slug
            and endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL)
            and gateway_supports_floor(endpoint, (PRIVACY_TIER_CONFIDENTIAL,))
        ):
            return model.id
    return None


def _provider_view(provider: Provider) -> dict[str, object]:
    from trusted_router.managed_retention import provider_retention_notice

    routing_status = "active" if provider_is_routable(provider) else "blocked"
    verified_route_model = _verified_route_model(provider)
    route_kind = "embedding" if verified_route_model == PHALA_QWEN_EMBED else "text"
    confidential_verified = (
        provider.slug != "trustedrouter"
        and provider_confidential_inference(provider, prepaid=True)
    )
    return {
        "id": provider.slug,
        "name": provider.name,
        "logo_url": provider_logo_url(provider.slug),
        "homepage_url": provider_homepage_url(provider.slug),
        "supports_prepaid": provider.supports_prepaid,
        "supports_byok": provider.supports_byok,
        "routing_status": routing_status,
        "routing_status_label": "Active" if routing_status == "active" else "Not routable",
        "attested_gateway": provider.attested_gateway,
        "gateway_stores_content": provider.stores_content,
        "zero_data_retention": provider.provider_zero_data_retention,
        "prepaid_zero_data_retention": provider.prepaid_zero_data_retention,
        "retention_notice": provider_retention_notice(provider.slug),
        "prepaid_zero_data_retention_effective_on": (
            provider.prepaid_zero_data_retention_effective_on
        ),
        "confidential_compute": provider.provider_confidential_compute,
        "provider_e2ee": provider.provider_e2ee,
        "zero_data_retention_label": (
            "yes"
            if provider.provider_zero_data_retention is True
            or provider.prepaid_zero_data_retention
            else f"scheduled {provider.prepaid_zero_data_retention_effective_on}"
            if provider.prepaid_zero_data_retention_effective_on
            else _policy_label(provider.provider_zero_data_retention)
        ),
        "zero_data_retention_scope_label": (
            "All routes"
            if provider.provider_zero_data_retention is True
            else "Reviewed TR-funded routes only; check each model"
            if provider.prepaid_zero_data_retention
            else None
        ),
        "confidential_compute_label": _policy_label(provider.provider_confidential_compute),
        "provider_e2ee_label": _policy_label(provider.provider_e2ee),
        "verified_route_model": verified_route_model,
        "confidential_inference_verified": confidential_verified or verified_route_model is not None,
        "trusted_provider": provider_has_trusted_route(provider),
        "confidential_inference_label": (
            f"Verified on one managed {route_kind} route" if verified_route_model
            else "Verified" if confidential_verified else "Not verified"
        ),
        "policy": provider.provider_policy,
        "policy_url": provider.provider_policy_url,
        "privacy_tier": (
            f"Verified (managed {verified_route_model} {route_kind} only)" if verified_route_model
            else _provider_privacy_tier(provider)
        ),
        "detail_href": f"/providers/{provider_page_slug(provider.slug)}",
    }


def _provider_detail_view(
    provider: Provider,
    *,
    served_models: list[dict[str, object]],
) -> dict[str, object]:
    view = _provider_view(provider)
    view["trusted_local_models"] = _trusted_local_models(provider)
    view["served_model_count"] = len(served_models)
    view["credits_model_count"] = len(served_models)
    view["profile"] = PROVIDER_BRANDS.get(provider.slug)
    view["inference_locations"] = provider_inference_locations(provider.slug)
    view["geography"] = provider_geography(provider.slug)
    location_snapshot = provider_model_locations(provider.slug)
    view["location_snapshot_at"] = location_snapshot.generated_at
    view["model_locations"] = [
        {"id": model["id"], "regions": location_snapshot.model_regions[str(model["id"])]}
        for model in served_models
        if str(model["id"]) in location_snapshot.model_regions
    ]
    return view


def _provider_faq_items(
    provider: Provider,
    *,
    model_count: int,
    verified_route_model: str | None = None,
) -> tuple[tuple[str, str], ...]:
    if provider.slug == "trustedrouter":
        zdr_answer = (
            f"{CONTENT_HANDLING_CLAIM} For the downstream model provider, select "
            "trustedrouter/zdr or set provider.min_privacy to zdr so the router "
            "considers only eligible routes."
        )
    elif provider.provider_zero_data_retention is True:
        zdr_answer = (
            f"TrustedRouter records {provider.name} as supporting provider-level zero "
            "data retention based on the policy source linked on this page. This is a "
            "provider policy claim, separate from TrustedRouter's content-stateless "
            "real-time gateway and from end-to-end confidential compute."
        )
    elif provider.prepaid_zero_data_retention:
        zdr_answer = (
            f"Reviewed managed {provider.name} routes can qualify for zero data "
            "retention. Check the exact model's endpoint policy: safety-retention, "
            "durable-cache and unreviewed routes are excluded. BYOK does not inherit "
            "this classification. Use provider.min_privacy=zdr to enforce eligibility."
        )
    elif provider.prepaid_zero_data_retention_effective_on:
        zdr_answer = (
            f"TrustedRouter records {provider.name}'s prepaid zero-data-retention policy "
            f"as scheduled for {provider.prepaid_zero_data_retention_effective_on}. Until "
            "then, the router does not treat those routes as ZDR-eligible."
        )
    else:
        zdr_answer = (
            f"TrustedRouter does not currently mark {provider.name} as provider-level zero "
            "data retention. Use trustedrouter/zdr or provider.min_privacy=zdr to select a "
            "different eligible route, and review the linked policy source for changes."
        )

    if provider.slug == "trustedrouter":
        e2ee_answer = (
            "TrustedRouter's attestation verifies the gateway, not every downstream model "
            "provider. Check the selected provider's verified confidential inference status "
            "and require provider.min_privacy=confidential for the full provider path."
        )
    elif _trusted_local_models(provider):
        e2ee_answer = (
            "For gateway-local Hixtube models, TLS terminates in the same attested GCP gateway that runs the model. "
            "No remote Hixtube server receives the text."
        )
    elif verified_route_model == PHALA_QWEN_EMBED:
        e2ee_answer = (
            f"Yes, only for the managed {PHALA_QWEN_EMBED} embedding route. "
            "TrustedRouter checks the gateway and worker before sending input and verifies "
            "the signed receipt before returning vectors. This does not cover Phala chat. "
            "Set provider.min_privacy=confidential to require verified inference."
        )
    elif verified_route_model:
        e2ee_answer = (
            f"Yes, but only for the managed {verified_route_model} text route. "
            f"TrustedRouter verifies {provider.name}'s attested compute and serving TLS "
            "certificate before sending the request. This does not apply to other routes. "
            "Set provider.min_privacy=confidential to require verified inference."
        )
    elif provider.provider_e2ee and provider.provider_confidential_compute:
        e2ee_answer = (
            f"TrustedRouter records {provider.name} as supporting provider-side "
            "confidential compute and end-to-end encrypted inference. The route-specific "
            "model page shows whether that protection applies to a particular endpoint."
        )
    else:
        e2ee_answer = (
            f"TrustedRouter does not currently mark {provider.name} as end-to-end "
            "encrypted at the provider boundary. The TrustedRouter gateway is still "
            "attested, but the selected provider normally receives the request in order "
            "to run the model. Use trustedrouter/e2e for the stronger route requirement."
        )

    return (
        (f"Does {provider.name} have zero data retention?", zdr_answer),
        (f"Is {provider.name} end-to-end encrypted?", e2ee_answer),
        (
            f"Which {provider.name} models are available through TrustedRouter?",
            f"This page currently lists {model_count} public {provider.name} model"
            f"{'s' if model_count != 1 else ''}, with live pricing, route count, context "
            "length, measured performance when available, and links to each model's "
            "provider and benchmark pages.",
        ),
    )


def _provider_privacy_tier(provider: Provider) -> str:
    if provider.slug == "trustedrouter":
        return "TR gateway"
    if provider_confidential_inference(provider, prepaid=True):
        if provider_has_trusted_route(provider):
            return "Trusted"
        return "Verified"
    if provider.provider_zero_data_retention:
        return "ZDR"
    if provider.prepaid_zero_data_retention:
        return "ZDR"
    if provider.provider_confidential_compute:
        return "Unverified provider claim"
    return "No provider claim"


def _policy_label(value: bool | None) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return "not claimed"


def _long_prompt_price_lines(endpoint: ModelEndpoint, model: Model) -> list[str]:
    tiers = public_token_price_tiers(endpoint, model)
    lines = []
    for previous, tier in zip(tiers, tiers[1:], strict=False):
        maximum = tier.max_prompt_tokens
        scope = f"Prompts over {previous.max_prompt_tokens or 0:,} tokens"
        if maximum is not None:
            scope += f" (up to {maximum:,})"
        prompt = _price(tier.prompt_price_microdollars_per_million_tokens, include_zero=True)
        completion = _price(tier.completion_price_microdollars_per_million_tokens, include_zero=True)
        lines.append(
            f"{scope}: {prompt.removesuffix('/1M')} in / "
            f"{completion.removesuffix('/1M')} out per 1M"
        )
    return lines


def _headline_prompt_scope(model: Model, endpoints: Sequence[ModelEndpoint]) -> str:
    if model.id in META_MODEL_IDS or not endpoints:
        return ""
    headline = min(endpoints, key=lambda endpoint: endpoint.prompt_price_microdollars_per_million_tokens)
    tiers = public_token_price_tiers(headline, model)
    if tiers and tiers[0].max_prompt_tokens is not None:
        return f"for prompts up to {tiers[0].max_prompt_tokens:,} tokens"
    return ""


def _model_detail_view(
    model: Model,
    *,
    active_section: str | None = None,
    test_mode: bool = False,
    include_section_links: bool = True,
    performance_by_model: dict[str, list[dict[str, Any]]] | None = None,
    credits_endpoints: Sequence[ModelEndpoint] | None = None,
) -> dict[str, object]:
    """`credits_endpoints` lets a caller that already holds the model's
    Credits endpoints pass them in instead of deriving them again."""
    publisher = _model_publisher(model)
    speech = SPEECH_MODELS.get(model.id)
    transcription = TRANSCRIPTION_MODELS.get(model.id)
    is_meta = model.id in META_MODEL_IDS
    context_length = published_context_length(model) if is_meta else model.context_length
    fixed_price = is_meta and (
        model.prompt_price_microdollars_per_million_tokens > 0
        or model.completion_price_microdollars_per_million_tokens > 0
    )
    endpoints = (
        list(credits_endpoints)
        if credits_endpoints is not None
        else _credits_endpoints(endpoints_for_model(model.id))
    )
    candidate_models = []
    if not model.hidden_public_metadata:
        candidate_models = [
            _model_view(candidate, test_mode=test_mode)
            for candidate in meta_candidate_models(model.id)
        ]
    endpoint_views: list[dict[str, object]] = []
    # Reuse the bounded, precomputed leaderboard snapshot; never probe a
    # provider or scan request storage while rendering a model page.
    measured_rows = (
        performance_by_model.get(model.id, []) if performance_by_model is not None
        else measured_for_model(model.id, test_mode=test_mode)
    )
    measured_by_provider = {str(row.get("provider")): row for row in measured_rows}
    for endpoint in endpoints:
        slug = listing_provider(endpoint)
        ep_provider = PROVIDERS.get(endpoint.provider)
        endpoint_views.append(
            {
                "provider": PROVIDERS[slug].name if slug in PROVIDERS else slug,
                "provider_slug": slug,
                "provider_href": f"/providers/{provider_page_slug(slug)}",
                "provider_logo_url": provider_logo_url(slug),
                "prompt_price": fetch_price_label() if model.id == FETCH_MODEL_ID else transcription.price_label if transcription else speech.non_token_price_label if speech and not speech.token_billed else _price(
                    endpoint.prompt_price_microdollars_per_million_tokens,
                    include_zero=model_kind(model) in ("image", "video")
                    or (endpoint.provider, endpoint.model_id) in SPONSORED_PROVIDER_MODELS,
                ),
                "cached_prompt_price": "Not applicable" if speech or transcription or model.id == FETCH_MODEL_ID else _cached_prompt_price_range((endpoint,)),
                "completion_price": "Included" if transcription or (speech and not speech.token_billed) or model.id == FETCH_MODEL_ID else _endpoint_price_range(
                    (endpoint,), "completion_price_microdollars_per_million_tokens"
                ),
                "prompt_microdollars_per_million_tokens": endpoint.prompt_price_microdollars_per_million_tokens,
                "completion_microdollars_per_million_tokens": endpoint.completion_price_microdollars_per_million_tokens,
                "cached_prompt_microdollars_per_million_tokens": _cached_prompt_prices((endpoint,)),
                "long_prompt_prices": _long_prompt_price_lines(endpoint, model),
                "pricing_schedule": provider_pricing_schedule(
                    endpoint.provider,
                    endpoint.model_id,
                ),
                "attested_gateway": ep_provider.attested_gateway if ep_provider else False,
                "privacy_tier": endpoint_privacy_tier(endpoint) if ep_provider else PRIVACY_TIER_STANDARD,
                "provider_zero_data_retention": (
                    endpoint_zero_data_retention(endpoint) if ep_provider else None
                ),
                "provider_confidential_compute": (
                    endpoint_confidential_compute(endpoint) if ep_provider else None
                ),
                "provider_e2ee": endpoint_e2ee(endpoint) if ep_provider else None,
                "provider_policy": endpoint_provider_policy(endpoint) if ep_provider else "",
                "retention": endpoint_retention_metadata(endpoint) if ep_provider else None,
                "endpoint_id": endpoint.id,
                "precision": endpoint_precision_metadata(endpoint),
                "geography": provider_geography(endpoint.provider),
                "provider_policy_url": endpoint_provider_policy_url(endpoint),
                "measured": measured_by_provider.get(slug) or measured_by_provider.get(endpoint.provider),
            }
        )
    # Keep shared endpoint data price-first. Only the comparison table
    # groups these rows by privacy, using this order to break ties.
    endpoint_views.sort(
        key=lambda view: (
            cast(int, view["prompt_microdollars_per_million_tokens"])
            + cast(int, view["completion_microdollars_per_million_tokens"]),
            str(view["provider"]),
        )
    )
    section_links = _model_section_links(
        model.id,
        active_section=active_section,
        include_sections=not is_meta and include_section_links,
        test_mode=test_mode,
        performance_by_model=performance_by_model,
    )
    return {
        "id": model.id,
        "name": model_display_name(model),
        "kind": model_kind(model),
        "provider": publisher.name,
        "publisher_slug": publisher.slug,
        "context_length": f"{context_length:,}",
        "context_length_int": context_length,
        "fixed_price": fixed_price,
        "speech": speech_metadata(model.id) if speech else None,
        "transcription": transcription_metadata(model.id) if transcription else None,
        "fetch": fetch_metadata() if model.id == FETCH_MODEL_ID else None,
        "prompt_price": fetch_price_label() if model.id == FETCH_MODEL_ID else transcription.price_label if transcription else speech.non_token_price_label if speech and not speech.token_billed else _price(
            model.prompt_price_microdollars_per_million_tokens,
            include_zero=(model.provider, model.id) in SPONSORED_PROVIDER_MODELS,
        ),
        "cached_prompt_price": (
            "Not applicable" if speech or transcription or model.id == FETCH_MODEL_ID else "selected route" if is_meta else _cached_prompt_price_range(endpoints)
        ),
        "cached_prompt_microdollars": (
            [] if speech or transcription or model.id == FETCH_MODEL_ID or is_meta else _cached_prompt_prices(endpoints)
        ),
        "completion_price": "Included" if transcription or (speech and not speech.token_billed) or model.id == FETCH_MODEL_ID else _price(
            model.completion_price_microdollars_per_million_tokens,
            include_zero=_sells_only_decisions(model)
            or (model.provider, model.id) in INPUT_ONLY_PROVIDER_MODELS | SPONSORED_PROVIDER_MODELS,
        ),
        "minimum_charge": (
            format_money_precise(model.minimum_charge_microdollars)
            if model.minimum_charge_microdollars
            else None
        ),
        "endpoints": endpoint_views,
        "endpoint_count": len(endpoint_views),
        "providers": _endpoint_provider_views(endpoints, fallback_provider=model.provider),
        "benchmarks_href": (
            f"/models/{model.id}/benchmarks" if not is_meta and scores_for_model(model.id) else None
        ),
        "providers_href": (
            f"/models/{model.id}/providers" if not is_meta and len(endpoints) >= 2 else None
        ),
        "pricing_href": (
            f"/models/{model.id}/pricing" if not is_meta and len(endpoints) >= 2 else None
        ),
        "section_links": section_links,
        "performance_href": next(
            (
                str(link["href"])
                for link in section_links
                if link["label"] == MODEL_SEO_SECTION_LABELS["performance"]
            ),
            None,
        ),
        "uptime_href": next(
            (
                str(link["href"])
                for link in section_links
                if link["label"] == MODEL_SEO_SECTION_LABELS["uptime"]
            ),
            None,
        ),
        "is_meta": is_meta,
        "configuration_hidden": model.hidden_public_metadata,
        "usage_estimation": provider_usage_estimation_policy(model.provider),
        "documentation": (
            model.documentation.to_dict()
            if model.documentation is not None
            else None
        ),
        "open_weights": model_open_weights(model),
        "us_provider_available": model_us_provider_available(model),
        "eu_focused_provider_available": model_eu_focused_provider_available(model),
        "orchestration_primitive": orchestration_primitive(model.id),
        "orchestration_role": orchestration_role(model.id),
        "canonical_model_id": canonical_orchestration_model_id(model.id),
        "candidate_models": candidate_models,
        "supports_chat": serves_bare_chat(model),
        "supports_messages": model.supports_messages,
        "supports_embeddings": model.supports_embeddings,
        "supports_rerank": model.supports_rerank,
        # Same rule as the public catalog shape: hosted and named decision
        # models, and the chat models the gateway drives on the decide route.
        "supports_decide": model.supports_decide or model.id in NATIVE_DECISION_MODEL_IDS,
        # Keep the public billing claim tied to an actual Credits route. Meta
        # models are the only exception because they authorize component
        # routes dynamically rather than carrying direct endpoint rows.
        "prepaid": bool(endpoints) or (is_meta and model.prepaid_available),
        "byok": model.byok_available,
    }


def _model_section_links(
    model_id: str,
    *,
    active_section: str | None,
    include_sections: bool = True,
    test_mode: bool,
    performance_by_model: dict[str, list[dict[str, Any]]] | None,
) -> list[dict[str, object]]:
    links: list[dict[str, object]] = [
        {
            "label": "Overview",
            "href": f"/models/{model_id}",
            "active": active_section is None,
        }
    ]
    if not include_sections:
        return links
    model = MODELS.get(model_id)
    if model is None:
        return links
    if performance_by_model is None:
        performance_by_model, _, _ = _model_performance_snapshot(model_id, test_mode=test_mode)
    performance_rows = performance_by_model.get(model_id, [])
    parent = _COMPARISON_PARENT.get(model_id)
    if parent and parent in performance_by_model and _model_section_indexable(
        MODELS[parent], "performance", performance_by_model[parent],
    ):
        links.append({"label": "Compare all tiers", "href": f"/models/{parent}/performance", "active": False})
    for section in MODEL_SEO_SECTIONS:
        if section != active_section and not _model_section_indexable(model, section, performance_rows):
            continue
        links.append(
            {
                "label": MODEL_SEO_SECTION_LABELS[section],
                "href": f"/models/{model_id}/{section}",
                "active": active_section == section,
            }
        )
    return links


# The rerank pricing section says "Prices are USD per million input tokens,
# prepaid, counting the query once per document plus every document."
_RERANK_PRICING_DESCRIPTION_TAILS = ("The query counts once per document.", "Prices are in US dollars.")
# The rerank API section says "Rerank is not yet served on the AWS or Azure API
# hosts." and links POST /v1/rerank to the docs.
_RERANK_API_DESCRIPTION_TAILS = ("Rerank is not yet on AWS or Azure.", "See the docs for the request format.")


def _has_throughput_samples(row: Mapping[str, Any]) -> bool:
    return int(row.get("throughput_sample_count") or 0) >= 2


def _measured_throughput(row: Mapping[str, Any]) -> float | None:
    value = row.get("p50_tokens_per_second")
    # A missing completion median means some rates may be legacy delivery
    # speeds without first-token wait. Never compare them to timed probes.
    if value is None or row.get("p50_completion_ms") is None or not _has_throughput_samples(row):
        return None
    return float(value)


def _speed_percentiles(
    by_model: dict[str, dict[str, dict[str, Any]]], provider: str | None = None,
) -> dict[tuple[str, str], tuple[int, int]]:
    """Share of other hosts beaten, with half credit for ties. Sort each exact model once."""
    result = {}
    for model, hosts in by_model.items():
        # The leaderboard still displays the original slugs. Only the
        # winning observation for each canonical host should receive a score.
        speeds = {
            row["provider"]: speed for row in hosts.values()
            if (speed := _measured_throughput(row)) is not None and speed > 0 and row["p50_completion_ms"] > 0
        }
        if len(speeds) < 2 or (provider is not None and provider not in speeds):
            continue
        ordered = sorted(speeds.values())
        for slug, speed in speeds.items():
            if provider is not None and slug != provider:
                continue
            slower = bisect_left(ordered, speed)
            tied = bisect_right(ordered, speed) - slower - 1
            percentile = round(100 * (slower + tied / 2) / (len(ordered) - 1))
            result[model, slug] = (percentile, len(ordered))
    return result


def _has_measured_completion(row: Mapping[str, Any]) -> bool:
    return (
        _has_throughput_samples(row)
        and row.get("p50_completion_ms") is not None
        and row.get("p95_completion_ms") is not None
        and row.get("p50_completion_output_tokens") is not None
    )


def _has_throughput_comparison(measured: Sequence[Mapping[str, Any]]) -> bool:
    return sum(_measured_throughput(row) is not None for row in measured) >= 2


def _model_speed_summary(
    model: Model,
    measured: Sequence[dict[str, Any]],
    speed_rows: Sequence[dict[str, Any]],
    completion_rows: Sequence[dict[str, Any]],
) -> str | None:
    """Use the charts' ranked rows so ties and partial snapshots agree."""
    def host(row: Mapping[str, Any]) -> str:
        slug = str(row["provider"])
        provider = _public_provider(slug)
        name = provider.name if provider else slug
        return f"{name} ({row['tier']})" if row.get("tier") else name

    summary = ""
    if len(speed_rows) >= 2:
        fastest = speed_rows[0]
        summary = (
            f"Fastest measured host for {model_display_name(model)}: {host(fastest)} "
            f"at {float(fastest['p50_tokens_per_second']):.0f} tok/s"
        )
        ttft = [row for row in measured if row.get("p50_ttft_ms") is not None and int(row.get("ttft_sample_count") or 0) >= 2]
        if len(ttft) >= 2:
            lowest = min(ttft, key=lambda row: float(row["p50_ttft_ms"]))
            summary += f"; lowest p50 TTFT: {host(lowest)} at {float(lowest['p50_ttft_ms']):.0f} ms"
    if len(completion_rows) >= 2:
        first_finished = completion_rows[0]
        tokens = round(float(first_finished["p50_completion_output_tokens"]))
        seconds = float(first_finished["p50_completion_ms"]) / 1000
        summary += "; fastest" if summary else "Fastest"
        summary += f" to complete a ~{tokens}-token response: {host(first_finished)} at {seconds:.1f} s"
    return summary + "." if summary else None


def _model_section_description(model: Model, section: str, *, measured_hosts: int = 0) -> str:
    name = _snippet_name(_seo_model_name(model))
    if section == "performance":
        hosts = f"{measured_hosts} measured host{'s' if measured_hosts != 1 else ''}"
        return fit_seo_description(
            (
                f"Compare {name} speed across {hosts}: tokens/sec, p50 and p95 latency, sample counts, and provider uptime on TrustedRouter.",
                f"Compare {name} speed across {hosts}: tokens/sec, latency, and sample counts on TrustedRouter.",
                f"Compare {name} speed across {hosts}: tokens/sec and latency.",
                f"{name} speed across {hosts}.",
            ),
            "Measurements use complete request time.",
            "Compare provider throughput and latency.",
            fallback=(f"Compare tokens/sec and latency across {hosts} on TrustedRouter, with sample counts, provider uptime, and measured route performance.",),
        )
    label = MODEL_SEO_SECTION_LABELS[section].lower()
    ladder = _model_section_phrasings(model, section, name, f"every {name} route")
    if ladder is None:
        return f"Review {name} {label}, provider routes, pricing, privacy, and API support on TrustedRouter."
    phrasings, tails = ladder
    # A name too long for any phrasing is left out whole, never cut.
    fallback = _model_section_phrasings(model, section, "this model", "every route serving this model")
    return fit_seo_description(phrasings, *tails, fallback=fallback[0] if fallback else ())


def _model_section_phrasings(
    model: Model, section: str, name: str, every_route: str,
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """One section's snippet phrasings and tails, naming the model as `name`."""
    # Each section's phrasings drop detail at most 40 characters at a time as
    # the model name grows, so every snippet stays a whole sentence in range.
    if section == "benchmarks":
        scores = f"Review independent benchmark scores and TrustedRouter route measurements for {name}"
        return (
            f"{scores}, with cited sources and links to current evaluation results.",
            f"{scores}, with cited sources.",
            f"Review independent benchmark scores and route measurements for {name}.",
            f"Review benchmark scores for {name}.",
        ), ()
    if section == "providers":
        routes = f"See every provider route serving {name} on TrustedRouter"
        return (
            f"{routes}, with current availability, regional coverage, privacy posture, token pricing, "
            "and provider details.",
            f"{routes}, with current availability, regional coverage, and token pricing.",
            f"{routes}, with current availability and token pricing.",
            f"{routes}, with token pricing.",
            f"See every provider route serving {name}.",
        ), ()
    if section == "pricing":
        if model.supports_rerank:
            return (
                f"Compare prepaid prices per million input tokens for {name} on the GCP API hosts.",
                f"Compare prepaid input-token prices for {name}.",
            ), _RERANK_PRICING_DESCRIPTION_TAILS
        scope = _headline_prompt_scope(model, _credits_endpoints(endpoints_for_model(model.id)))
        compare = f"Compare prompt and completion token prices for {every_route} on TrustedRouter"
        phrasings: tuple[str, ...] = (
            f"{compare}, including provider-specific cached-input rates.",
            f"{compare}, including cached-input rates.",
            f"{compare}.",
            f"Compare token prices for {every_route}.",
        )
        if scope:
            # The headline caveat leads while it fits; a long name drops it last.
            caveat = f"Headline prices apply {scope}."
            phrasings = (*(f"{caveat} {phrasing}" for phrasing in phrasings), *phrasings[2:])
        return phrasings, ()
    if section == "uptime":
        uptime = f"Review uptime, current status, provider diversity, and regional route health for {name} on TrustedRouter"
        return (
            f"{uptime} using continuously collected metadata-only measurements.",
            f"{uptime} using metadata-only measurements.",
            f"{uptime}.",
            f"Review uptime and regional route health for {name} on TrustedRouter.",
            f"Review uptime and route health for {name}.",
        ), ()
    if section == "api":
        if model.supports_rerank:
            return (
                f"Call {name} through POST /v1/rerank on TrustedRouter: prepaid, on the GCP API hosts.",
                f"Call {name} through POST /v1/rerank.",
            ), _RERANK_API_DESCRIPTION_TAILS
        quickstart = f"Use the OpenAI-compatible API quickstart for {name} on TrustedRouter"
        return (
            f"{quickstart}, with model IDs, streaming examples, authentication, fallback behavior, "
            "and SDK configuration.",
            f"{quickstart}, with model IDs, streaming examples, and authentication.",
            f"{quickstart}, with model IDs and streaming examples.",
            f"{quickstart}.",
            f"Call {name} through the OpenAI-compatible API.",
        ), ()
    return None

def _model_section_indexable(
    model: Model,
    section: str,
    measured: Sequence[dict[str, object]],
) -> bool:
    if section == "performance":
        sample_count = sum(_sample_count(row) for row in measured)
        # Sustained probes intentionally do not count as availability samples.
        # A measured speed comparison can therefore qualify independently.
        return sample_count >= MODEL_PERFORMANCE_INDEX_MIN_SAMPLES or _has_throughput_comparison(measured)
    if section in {"providers", "pricing"}:
        return len(_credits_endpoints(endpoints_for_model(model.id))) >= 2
    if section == "benchmarks":
        return bool(scores_for_model(model.id))
    return False


def _model_section_json_ld(
    settings: Settings,
    model: Model,
    *,
    section: str,
    section_url: str,
    base_model_url: str,
    measured: Sequence[dict[str, object]],
) -> str:
    display_name = model_display_name(model)
    nodes: list[dict[str, object] | None] = [
        _breadcrumb_node(
            settings,
            (
                ("Home", "/"),
                ("Models", "/models"),
                (display_name, f"/models/{model.id}"),
                (MODEL_SEO_SECTION_LABELS[section], f"/models/{model.id}/{section}"),
            ),
        ),
        _model_service_node(settings, model, base_model_url),
    ]
    if section == "performance":
        sample_count = sum(_sample_count(row) for row in measured)
        speed_count = sum(_sample_count(row, "throughput_sample_count") for row in measured)
        nodes.append(
            _dataset_node(
                name=f"{display_name} TrustedRouter performance measurements",
                description=(
                    f"Measured TTFT, throughput, and uptime for {display_name} "
                    f"across TrustedRouter provider routes. {speed_count} throughput samples "
                    f"and {sample_count} availability samples."
                ),
                url=section_url,
                keywords=("LLM latency", display_name, "provider performance"),
            )
        )
    return _json_ld_graph(settings, *nodes)


def _sample_count(row: Mapping[str, object], key: str = "sample_count") -> int:
    value = row.get(key)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return 0


def _benchmark_links(model: Model) -> list[dict[str, str]]:
    provider_links = list(_PROVIDER_MODEL_INFO_LINKS.get(model.provider, ()))
    model_links = list(_MODEL_SPECIFIC_BENCHMARK_LINKS.get(model.id, ()))
    return [
        {
            "label": "TrustedRouter uptime page",
            "href": f"/models/{model.id}/uptime",
            "kind": "TrustedRouter measurement",
        },
        *model_links,
        *provider_links,
        *_BENCHMARK_INDEX_LINKS,
    ]


def _public_models_for_seo() -> list[Model]:
    return sorted(
        [model for model in MODELS.values() if model.id not in META_MODEL_IDS
         and is_publicly_listed(model) and not is_listing_alias(model.id, MODELS)],
        key=lambda model: model.id,
    )


def _llms_model_rows(*, test_mode: bool = False) -> list[dict[str, object]]:
    """Return the complete public catalog used by the agent-facing full document."""
    models = sorted(
        (model for model in MODELS.values() if model.id != MONITOR_MODEL_ID
         and is_publicly_listed(model) and not is_listing_alias(model.id, MODELS)),
        key=lambda model: model.id,
    )
    return [_model_view(model, test_mode=test_mode) for model in models]


@lru_cache(maxsize=1)
def _model_comparison_pairs() -> tuple[tuple[Model, Model], ...]:
    all_models = sorted(
        _public_models_for_seo(),
        key=lambda model: (
            -len(_credits_endpoints(endpoints_for_model(model.id))),
            -(model.context_length or 0),
            model.id.lower(),
        ),
    )
    core_models = all_models[:MODEL_COMPARE_MODEL_LIMIT]
    core_pairs = [
        tuple(sorted(pair, key=lambda model: model.id.casefold()))
        for pair in combinations(core_models, 2)
        if pair[0].id.casefold() != pair[1].id.casefold()
    ]
    public = {model.id: model for model in all_models}
    selected = [(public[a], public[b]) for a, b in SEARCH_COMPARISONS if a in public and b in public]
    core_pairs = selected + [pair for pair in core_pairs if (pair[0].id, pair[1].id) not in SEARCH_COMPARISONS]
    core_budget = max(0, MODEL_COMPARE_URL_LIMIT - len(all_models))
    pairs = cast(list[tuple[Model, Model]], core_pairs[:core_budget])
    seen = {frozenset((left.id.casefold(), right.id.casefold())) for left, right in pairs}
    covered = {model.id for pair in pairs for model in pair}
    anchors = core_models[: min(12, len(core_models))]

    # For specialized models, suggest a peer that can do the same job.
    # Use catalog order to prefer well-served peers and keep existing chat anchors.
    specialized_peers: dict[tuple[bool, bool, tuple[str, ...]], list[Model]] = {}
    for candidate in all_models:
        if not candidate.supports_chat:
            task = (candidate.supports_embeddings, candidate.supports_decide, candidate.output_modalities)
            specialized_peers.setdefault(task, []).append(candidate)

    for index, model in enumerate(all_models):
        if model.id in covered or not anchors:
            continue
        anchor = anchors[index % len(anchors)]
        if anchor.id.casefold() == model.id.casefold():
            anchor = anchors[(index + 1) % len(anchors)]
        if not model.supports_chat:
            task = (model.supports_embeddings, model.supports_decide, model.output_modalities)
            anchor = next((peer for peer in specialized_peers[task] if peer.id != model.id), anchor)
        pair = tuple(sorted((model, anchor), key=lambda item: item.id.casefold()))
        key = frozenset((pair[0].id.casefold(), pair[1].id.casefold()))
        if len(key) != 2 or key in seen:
            continue
        pairs.append((pair[0], pair[1]))
        seen.add(key)
        covered.update((pair[0].id, pair[1].id))

    for left, right in core_pairs[core_budget:]:
        key = frozenset((left.id.casefold(), right.id.casefold()))
        if key in seen:
            continue
        pairs.append((left, right))
        seen.add(key)
        if len(pairs) >= MODEL_COMPARE_URL_LIMIT:
            break
    return tuple(pairs[:MODEL_COMPARE_URL_LIMIT])


def _canonical_model_comparison_pair(
    left_id: str,
    right_id: str,
) -> tuple[Model, Model] | None:
    left = MODELS.get(left_id)
    right = MODELS.get(right_id)
    if (
        left is None
        or right is None
        or left.id in META_MODEL_IDS
        or right.id in META_MODEL_IDS
        or left.id == right.id
        or left.id.casefold() == right.id.casefold()
    ):
        return None
    ordered = sorted((left, right), key=lambda model: model.id.casefold())
    return ordered[0], ordered[1]


def canonical_model_comparison_path(left_id: str, right_id: str) -> str | None:
    """Return the one stable URL for an unordered pair of model ids."""
    pair = _canonical_model_comparison_pair(left_id, right_id)
    if pair is None:
        return None
    left, right = pair
    return f"/compare/models/{left.id}/vs/{right.id}"


def _seo_model_rows(*, test_mode: bool = False) -> list[dict[str, object]]:
    return [_model_view(model, test_mode=test_mode) for model in _public_models_for_seo()]


def _model_route_evidence(
    model: Model,
    *,
    test_mode: bool = False,
) -> dict[str, object]:
    endpoints = _credits_endpoints(endpoints_for_model(model.id))
    measured = measured_for_model(model.id, test_mode=test_mode)
    priced_endpoints = endpoints
    prompt_prices = [
        endpoint.prompt_price_microdollars_per_million_tokens for endpoint in priced_endpoints
    ]
    completion_prices = [
        endpoint.completion_price_microdollars_per_million_tokens for endpoint in priced_endpoints
    ]
    lowest_prompt = min(prompt_prices) if prompt_prices else None
    lowest_completion = min(completion_prices) if completion_prices else None
    speech = SPEECH_MODELS.get(model.id)
    transcription = TRANSCRIPTION_MODELS.get(model.id)
    audio_price = transcription.price_label if transcription else speech.non_token_price_label if speech and not speech.token_billed else None
    if model.id == FETCH_MODEL_ID:
        audio_price = fetch_price_label()
    # Set for image and video models billed per image or per second: those
    # with a published media price, or with no token price at all.
    media_kind = None
    if (kind := model_kind(model)) in ("image", "video"):
        listed = media_price(model, [endpoint.provider for endpoint in endpoints])
        if listed:
            audio_price = listed
            media_kind = kind
        elif not lowest_prompt and not lowest_completion:
            media_kind = kind

    ttft_rows = [
        row
        for row in measured
        if row.get("p50_ttft_ms") is not None and int(row.get("sample_count") or 0) >= 2
    ]
    fastest_ttft_row = min(
        ttft_rows,
        key=lambda row: int(row["p50_ttft_ms"]),
        default=None,
    )
    throughput_rows = [
        row
        for row in measured
        if row.get("p50_tokens_per_second") is not None
        and int(row.get("throughput_sample_count") or 0) >= 2
    ]
    fastest_throughput_row = max(
        throughput_rows,
        key=lambda row: float(row["p50_tokens_per_second"]),
        default=None,
    )
    uptime_rows = [
        row
        for row in measured
        if row.get("uptime") is not None and int(row.get("sample_count") or 0) > 0
    ]
    uptime_values = [float(row["uptime"]) * 100 for row in uptime_rows]
    if uptime_values:
        lowest_uptime = min(uptime_values)
        highest_uptime = max(uptime_values)
        uptime_range = (
            f"{lowest_uptime:.2f}%"
            if abs(highest_uptime - lowest_uptime) < 0.005
            else f"{lowest_uptime:.2f}% to {highest_uptime:.2f}%"
        )
    else:
        uptime_range = "not enough data"

    fastest_ttft_ms = int(fastest_ttft_row["p50_ttft_ms"]) if fastest_ttft_row is not None else None
    fastest_throughput = (
        float(fastest_throughput_row["p50_tokens_per_second"])
        if fastest_throughput_row is not None
        else None
    )
    return {
        "media_kind": media_kind,
        "media_price_listed": media_kind is not None and audio_price is not None,
        # Some video models bill output tokens only; their input price is a real $0.
        "lowest_prompt_price": (
            (audio_price or _price(
                lowest_prompt, include_zero=kind in ("image", "video")
                or (model.provider, model.id) in SPONSORED_PROVIDER_MODELS,
            ))
            if lowest_prompt is not None
            else None
        ),
        "lowest_completion_price": (
            "Included" if audio_price and endpoints else _price(
                lowest_completion,
                # A decision's output is often free: its $0 is a price, not a gap.
                include_zero=_sells_only_decisions(model)
                or (model.provider, model.id) in INPUT_ONLY_PROVIDER_MODELS | SPONSORED_PROVIDER_MODELS,
            )
            if lowest_completion is not None
            else None
        ),
        "fastest_ttft_ms": fastest_ttft_ms,
        "fastest_ttft": (
            f"{fastest_ttft_ms} ms" if fastest_ttft_ms is not None else "not enough data"
        ),
        "fastest_ttft_provider": (
            str(fastest_ttft_row.get("provider") or "") if fastest_ttft_row is not None else ""
        ),
        "fastest_throughput": (
            f"{fastest_throughput:.0f} tok/s"
            if fastest_throughput is not None
            else "not enough data"
        ),
        "fastest_throughput_value": fastest_throughput,
        "fastest_throughput_provider": (
            str(fastest_throughput_row.get("provider") or "")
            if fastest_throughput_row is not None
            else ""
        ),
        "uptime_range": uptime_range,
        "has_throughput": fastest_throughput is not None,
        "has_uptime": bool(uptime_values),
        "route_count": len(endpoints),
        "provider_count": (
            len(_endpoint_provider_views(endpoints, fallback_provider=model.provider))
            if endpoints
            else 0
        ),
    }


def _model_faq_items(
    model: Model,
    *,
    route_evidence: Mapping[str, object],
    credits_endpoints: Sequence[ModelEndpoint] | None = None,
    site_domain: str | None = None,
) -> tuple[tuple[str, str], ...]:
    name = _hero_model_name(model)
    if credits_endpoints is None:
        credits_endpoints = _credits_endpoints(endpoints_for_model(model.id))
    provider_names = [
        provider["name"]
        for provider in _endpoint_provider_views(
            credits_endpoints,
            fallback_provider=model.provider,
        )
    ] if credits_endpoints else []
    # An orchestration's host is its internal selector, so its publisher is
    # named instead. Every other model lists the hosts that serve it, which
    # need not include its maker.
    publisher_name = _model_publisher(model).name
    if provider_names and model.id in META_MODEL_IDS and publisher_name is not None:
        provider_names = [publisher_name]
    alias_offers = _alias_offers(model)
    if not provider_names and (alias_offers or model.id in VARIABLE_PRICE_META_MODEL_IDS):
        provider_answer = "the providers of its current models"
    elif not provider_names:
        provider_answer = "no Credits provider route"
    elif len(provider_names) == 1:
        provider_answer = str(provider_names[0])
    else:
        provider_answer = ", ".join(str(name) for name in provider_names[:-1])
        provider_answer = f"{provider_answer}, and {provider_names[-1]}"
    if route_evidence["route_count"] and model.id == POLYPHEMUS_MODEL_ID:
        price_answer = (
            f"Choosing the model costs {route_evidence['lowest_prompt_price']} of prompt tokens. The model "
            "it chooses is billed separately, at the price of that model."
        )
    elif route_evidence["route_count"]:
        speech = SPEECH_MODELS.get(model.id)
        transcription = TRANSCRIPTION_MODELS.get(model.id)
        non_token_audio = (transcription is not None and not transcription.token_billed) or (speech is not None and not speech.token_billed)
        media_unit = {"image": "per image", "video": "per second of video"}.get(
            str(route_evidence.get("media_kind") or "")
        )
        if count := IMAGE_JOB_COUNTS.get(model.id):
            media_unit = f"per set of {count} images"
        media_lowest = route_evidence["lowest_prompt_price"]
        price_answer = (
            f"The current Credits price is {fetch_price_label()}. No token charge applies."
            if model.id == FETCH_MODEL_ID else
            f"The current lowest Credits price is {media_lowest}. {name} is billed {media_unit}, not per token."
            if media_unit and route_evidence.get("media_price_listed") else
            f"{name} is billed {media_unit}, not per token. The price for a request depends on its settings."
            if media_unit else
            f"The current Credits price is {route_evidence['lowest_prompt_price']}. "
            "Output is included; these are audio prices, not text-token prices."
            if non_token_audio else
            f"The current Credits price is "
            f"{str(route_evidence['lowest_prompt_price']).removesuffix('/1M')} per million input tokens."
            if model.supports_rerank else
            f"The current lowest Credits input price is "
            f"{route_evidence['lowest_prompt_price']} and the lowest Credits output price is "
            f"{route_evidence['lowest_completion_price']}. Prices are per one million tokens "
            "and come from the current route catalog."
        )
    elif model.id in VARIABLE_PRICE_META_MODEL_IDS:
        price_answer = (
            f"{name} has no price of its own. Each model call it makes is billed at the price of "
            "that model, so the cost depends on the models you choose."
        )
    elif alias_offers:
        input_price, output_price = _alias_price_texts(alias_offers)
        price_answer = (
            f"The current Credits price is {input_price} for input and {output_price} for output."
            if model.prompt_price_microdollars_per_million_tokens else
            f"{name} has no price of its own. Each model call it makes is billed at the price of "
            f"that model: currently {input_price} for input and {output_price} for output."
        )
    else:
        price_answer = (
            f"TrustedRouter currently publishes no Credits provider route for {name}, "
            "so no public Credits price is available."
        )
    if scope := _headline_prompt_scope(model, credits_endpoints):
        price_answer += f" Headline prices apply {scope}."
    provider_note = ""
    offer_sentences = _launch_offer_faq_sentences(model, site_domain)
    if offer_sentences is not None:
        provider_note = f" {offer_sentences[0]}"
        price_answer = f"{price_answer} {offer_sentences[1]}"
    return (
        (
            f"What model ID should I use for {name}?",
            f"Use {model.id} as the model field with POST /v1/rerank on the GCP API hosts."
            if model.supports_rerank else
            f"Use {model.id} as the model field with the TrustedRouter OpenAI-compatible "
            "API. Credits routing and provider fallback happen behind that model ID.",
        ),
        (
            "Do you log my prompts or outputs?",
            "No. Prompt and output content are intentionally excluded from the control plane "
            "and metadata systems. Optional content export requires explicit destination-level "
            "configuration.",
        ),
        (
            f"Which providers serve {name}?",
            f"TrustedRouter currently lists {provider_answer} for {name}. Provider "
            "availability and routing eligibility can change as catalog and health data update."
            f"{provider_note}",
        ),
        (
            f"How much does {name} cost through TrustedRouter?",
            price_answer,
        ),
        (
            f"How do I require zero data retention for {name}?",
            "Set provider.min_privacy to zdr on the request. TrustedRouter considers only "
            "routes with a recorded zero-data-retention posture and fails closed if no "
            "eligible route remains.",
        ),
    )


@lru_cache(maxsize=1)
def _model_comparison_index() -> dict[
    str,
    tuple[tuple[str, str, str, str, int], ...],
]:
    indexed: dict[str, list[tuple[str, str, str, str, int]]] = {}
    for left, right in _model_comparison_pairs():
        path = f"/compare/models/{left.id}/vs/{right.id}"
        row = (
            path,
            f"{model_display_name(left)} vs {model_display_name(right)}",
            left.id,
            right.id,
            len(_credits_endpoints(endpoints_for_model(left.id)))
            + len(_credits_endpoints(endpoints_for_model(right.id))),
        )
        for model_id in {left.id.casefold(), right.id.casefold()}:
            indexed.setdefault(model_id, []).append(row)
    return {
        model_id: tuple(sorted(rows, key=lambda row: (-row[4], row[0].casefold())))
        for model_id, rows in indexed.items()
    }


def _related_model_comparison_rows(
    *model_ids: str,
    exclude_path: str | None = None,
    limit: int = 6,
) -> list[dict[str, object]]:
    target_ids = {model_id.casefold() for model_id in model_ids}
    candidates: dict[str, tuple[str, str, str, str, int]] = {}
    comparison_index = _model_comparison_index()
    for model_id in target_ids:
        for indexed_row in comparison_index.get(model_id, ()):
            candidates[indexed_row[0]] = indexed_row

    ranked: list[tuple[int, bool, int, str, dict[str, object]]] = []
    for path, label, left_id, right_id, route_count in candidates.values():
        pair_ids = {left_id.casefold(), right_id.casefold()}
        shared = len(target_ids & pair_ids)
        if path == exclude_path:
            continue
        left_model, right_model = MODELS.get(left_id), MODELS.get(right_id)
        result_row: dict[str, object] = {
            "href": path,
            "label": label,
            "short_label": (
                f"{_hero_model_name(left_model)} vs {_hero_model_name(right_model)}"
                if left_model is not None and right_model is not None
                else label
            ),
            "left_id": left_id,
            "right_id": right_id,
            "route_count": route_count,
        }
        preferred = len(target_ids) == 1 and (left_id, right_id) in SEARCH_COMPARISONS
        ranked.append((-shared, not preferred, -route_count, path.casefold(), result_row))
    ranked.sort(key=lambda item: item[:4])
    return [item[4] for item in ranked[:limit]]


@lru_cache(maxsize=1)
def _model_comparison_neighbor_index() -> dict[
    str,
    tuple[tuple[str, str, str, str], ...],
]:
    pairs = _model_comparison_pairs()
    if len(pairs) < 2:
        return {}
    rows = [
        (
            f"/compare/models/{left.id}/vs/{right.id}",
            f"{model_display_name(left)} vs {model_display_name(right)}",
            f"{_hero_model_name(left)} vs {_hero_model_name(right)}",
        )
        for left, right in pairs
    ]
    return {
        path: (
            (*rows[(index - 1) % len(rows)], "Previous"),
            (*rows[(index + 1) % len(rows)], "Next"),
        )
        for index, (path, _label, _short) in enumerate(rows)
    }


def _model_comparison_neighbor_rows(
    left_id: str,
    right_id: str,
) -> list[dict[str, str]]:
    path = canonical_model_comparison_path(left_id, right_id)
    if path is None:
        return []
    return [
        {"href": href, "label": label, "short_label": short_label, "relation": relation}
        for href, label, short_label, relation in _model_comparison_neighbor_index().get(path, ())
    ]


def _comparison_view(
    left: Model,
    right: Model,
    *,
    test_mode: bool = False,
) -> dict[str, object]:
    priced_routes = (_cheapest_priced_route(left), _cheapest_priced_route(right))
    left_total, right_total = (
        route.prompt_price_microdollars_per_million_tokens + route.completion_price_microdollars_per_million_tokens
        if route is not None else 0
        for route in priced_routes
    )
    left_routes = len(_credits_endpoints(endpoints_for_model(left.id)))
    right_routes = len(_credits_endpoints(endpoints_for_model(right.id)))
    left_evidence = _model_route_evidence(left, test_mode=test_mode)
    right_evidence = _model_route_evidence(right, test_mode=test_mode)
    left_measured = cast(int | None, left_evidence["fastest_ttft_ms"])
    right_measured = cast(int | None, right_evidence["fastest_ttft_ms"])
    return {
        "summary_sentences": _comparison_summary_sentences(
            left,
            right,
            left_total=left_total,
            right_total=right_total,
            left_routes=left_routes,
            right_routes=right_routes,
            left_measured=left_measured,
            right_measured=right_measured,
        ),
        "priced_routes": priced_routes,
        "left_price": _compare_dollars(left_total) if left_total else None,
        "right_price": _compare_dollars(right_total) if right_total else None,
        # The table's price row, from a route price or a catalog reference
        # price; the snippet promises a price comparison only with it.
        "shows_price": all(_cheapest_total_microdollars(model) > 0 for model in (left, right)),
        "left_routes": left_routes,
        "right_routes": right_routes,
        "left_privacy": _privacy_summary(left),
        "right_privacy": _privacy_summary(right),
        # Rows and FAQ answers with no measurement for either model are left out.
        "has_ttft": left_measured is not None or right_measured is not None,
        # Titles and descriptions promise a speed comparison only when both are timed.
        "both_timed": left_measured is not None and right_measured is not None,
        "has_throughput": bool(left_evidence["has_throughput"] or right_evidence["has_throughput"]),
        "has_uptime": bool(left_evidence["has_uptime"] or right_evidence["has_uptime"]),
        # Route evidence for both models, reused by _comparison_board.
        "evidence": (left_evidence, right_evidence),
    }


_NUMBER_WORDS = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten"}
_SHARE_WORDS = {
    2: "about half as much",
    3: "about a third as much",
    4: "about a quarter as much",
    5: "about a fifth as much",
    6: "about a sixth as much",
    7: "about a seventh as much",
    8: "about an eighth as much",
    9: "about a ninth as much",
    10: "about a tenth as much",
}


def _compare_dollars(microdollars: int) -> str:
    value = Decimal(microdollars) / Decimal(MICRODOLLARS_PER_DOLLAR)
    if value >= Decimal("0.1"):
        return f"${value:.2f}"
    if value >= Decimal("0.001"):
        return f"${float(value):.2g}"
    return f"${value.normalize():f}"


def _compare_cents(microdollars: int) -> str:
    """A per-1M price rounded to cents. A price under one cent reads "under $0.01", never $0.00."""
    if microdollars <= 0:
        return "$0"
    value = Decimal(microdollars) / Decimal(MICRODOLLARS_PER_DOLLAR)
    if value < Decimal("0.01"):
        return "under $0.01"
    return f"${value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}"


def _compare_cached_price(view: Mapping[str, object]) -> str:
    """Cached input for the compare table: the route range in cents. Exact rates stay on the model page."""
    prices = cast(list[int], view.get("cached_prompt_microdollars") or [])
    if not prices:
        return str(view.get("cached_prompt_price") or "")
    short_low, short_high = _compare_cents(min(prices)), _compare_cents(max(prices))
    return short_low if short_low == short_high else f"{short_low} to {short_high}"


def _compare_tokens(count: int) -> str:
    if count >= 1_000:
        thousands = round(count / 1_000)
        if thousands < 1_000:
            return f"{thousands}K"
        return f"{count / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    return str(count)


def _compare_seconds(milliseconds: int) -> str:
    if milliseconds < 1_000:
        return f"{milliseconds / 1_000:.2f} s"
    return f"{milliseconds / 1_000:.1f} s"


def _provider_display_name(slug: str) -> str:
    provider = PROVIDERS.get(slug)
    return provider.name if provider else slug


def _cheapest_priced_route(model: Model) -> ModelEndpoint | None:
    priced = [
        endpoint
        for endpoint in _credits_endpoints(endpoints_for_model(model.id))
        if endpoint.prompt_price_microdollars_per_million_tokens
        or endpoint.completion_price_microdollars_per_million_tokens
    ]
    return min(
        priced,
        key=lambda endpoint: (
            endpoint.prompt_price_microdollars_per_million_tokens
            + endpoint.completion_price_microdollars_per_million_tokens,
            endpoint.provider,
        ),
        default=None,
    )


def _price_phrase(ratio: float) -> str | None:
    """How much less the cheaper model costs, given expensive / cheap.

    Differences under 25% are left out of the verdict; shares round half up,
    so 1.5x reads "costs less", not "about half as much".
    """
    if ratio < 1.25:
        return None
    share = int(ratio + 0.5)
    if share > 10:
        return "costs under a tenth as much"
    if share >= 2 and ratio >= 1.8:
        return f"costs {_SHARE_WORDS[share]}"
    return "costs less"


def _short_price_phrase(ratio: float) -> str | None:
    """_price_phrase for the phone verdict: the same cut-offs, shorter words."""
    phrase = _price_phrase(ratio)
    if phrase is None:
        return None
    share = int(ratio + 0.5)
    if share > 10:
        return "is over 10× cheaper"
    if phrase == "costs less":
        return "is cheaper"
    return f"is {share}× cheaper"


def _join_phrases(phrases: Sequence[str]) -> str:
    if len(phrases) == 1:
        return phrases[0]
    return ", ".join(phrases[:-1]) + " and " + phrases[-1]


def _summary_batch_price(endpoint: ModelEndpoint) -> str:
    """1,000 summaries with 2,000 uncached input and 500 output tokens each."""
    total = 2 * endpoint.prompt_price_microdollars_per_million_tokens
    return _compare_dollars(total + round(Decimal(endpoint.completion_price_microdollars_per_million_tokens) / 2))


def _comparison_board(
    left: Model,
    right: Model,
    *,
    left_view: Mapping[str, object],
    right_view: Mapping[str, object],
    comparison: Mapping[str, object],
    test_mode: bool = False,
) -> dict[str, object]:
    """The head-to-head table, its winners and the hero verdict.

    A row names a winner only when both sides have a number and the numbers
    differ; ties, gaps and descriptive rows stay neutral, so the tally and the
    green cells never claim more than the data shows.
    """
    models = (left, right)
    views = (left_view, right_view)
    evidence = cast(tuple[Mapping[str, object], Mapping[str, object]], comparison["evidence"])
    routes = cast(tuple[ModelEndpoint | None, ModelEndpoint | None], comparison["priced_routes"])
    rows: list[dict[str, object]] = []
    wins: tuple[list[str], list[str]] = ([], [])

    def cell(value: str, sub: str = "", *, href: str = "", muted: bool = False, badge: str = "") -> dict[str, object]:
        return {"value": value, "sub": sub, "href": href, "muted": muted, "badge": badge, "win": False}

    def add(
        key: str,
        label: str,
        cells: Sequence[dict[str, object]],
        numbers: Sequence[float | int | None] = (None, None),
        better: str = "",
    ) -> None:
        a, b = numbers
        if better and a is not None and b is not None and a != b:
            winner = 0 if (a < b) == (better == "low") else 1
            cells[winner]["win"] = True
            wins[winner].append(key)
        rows.append({"key": key, "label": label, "left": cells[0], "right": cells[1]})

    # Display a catalog reference when available. Only compare two priced Credits routes.
    totals = tuple(_cheapest_total_microdollars(model) for model in models)
    both_routed = all(route is not None for route in routes)
    if comparison["shows_price"]:
        add(
            "price",
            "Price, 1M in + 1M out",
            tuple(
                cell(
                    _compare_dollars(total),
                    f"{_provider_display_name(route.provider)}, cheapest route" if route is not None else "Catalog reference price",
                )
                for total, route in zip(totals, routes, strict=True)
            ),
            totals if both_routed else (None, None),
            "low",
        )
    if both_routed:
        add(
            "rates",
            "Input / output per 1M tokens",
            tuple(
                cell(
                    f"{_compare_dollars(cast(ModelEndpoint, route).prompt_price_microdollars_per_million_tokens)}"
                    f" / {_compare_dollars(cast(ModelEndpoint, route).completion_price_microdollars_per_million_tokens)}"
                )
                for route in routes
            ),
        )
    if (left.id, right.id) == ("deepseek/deepseek-v4.1-flash-1214", "z-ai/glm-5.4") and both_routed:
        add(
            "summaries",
            "1,000 summaries",
            tuple(cell(_summary_batch_price(cast(ModelEndpoint, route))) for route in routes),
        )
    cached = tuple(_compare_cached_price(view) for view in views)
    if any(cached):
        add("cached", "Cached input per 1M tokens", tuple(cell(value) if value else cell("Unlisted", muted=True) for value in cached))
    contexts = tuple(model.context_length or None for model in models)
    add(
        "context",
        "Context window",
        tuple(
            cell(_compare_tokens(length)) if length else cell("Unlisted", muted=True)
            for length in contexts
        ),
        contexts,
        "high",
    )
    if comparison["has_ttft"]:
        ttfts = tuple(cast(int | None, item["fastest_ttft_ms"]) for item in evidence)
        add(
            "ttft",
            "First token, p50",
            tuple(
                cell(_compare_seconds(ms), f"via {_provider_display_name(str(item['fastest_ttft_provider']))}")
                if ms is not None
                else cell("Measuring", muted=True)
                for ms, item in zip(ttfts, evidence, strict=True)
            ),
            ttfts,
            "low",
        )
    if comparison["has_throughput"]:
        speeds = tuple(cast(float | None, item["fastest_throughput_value"]) for item in evidence)
        add(
            "throughput",
            "Throughput",
            tuple(
                cell(f"{speed:.0f} tok/s", f"via {_provider_display_name(str(item['fastest_throughput_provider']))}")
                if speed is not None
                else cell("Measuring", muted=True)
                for speed, item in zip(speeds, evidence, strict=True)
            ),
            speeds,
            "high",
        )
    route_counts = (cast(int, comparison["left_routes"]), cast(int, comparison["right_routes"]))
    add(
        "routes",
        "Provider routes",
        tuple(cell(str(count), "with failover" if count > 1 else "") for count in route_counts),
        route_counts,
        "high",
    )
    privacy_cells = []
    for summary in (comparison["left_privacy"], comparison["right_privacy"]):
        if str(summary).startswith("has Verified"):
            privacy_cells.append(cell("", "Encrypted end to end, zero data retention", badge="Confidential"))
        elif summary == "has provider TEE claim":
            privacy_cells.append(cell("Provider TEE claim"))
        elif summary == "has ZDR route":
            privacy_cells.append(cell("", "Zero data retention route", badge="ZDR"))
        else:
            privacy_cells.append(cell("Varies by provider", muted=True))
    add("privacy", "Privacy", tuple(privacy_cells))
    if comparison["has_uptime"]:
        add(
            "uptime",
            "Recent route uptime range",
            tuple(
                cell(str(item["uptime_range"])) if item["has_uptime"] else cell("Measuring", muted=True)
                for item in evidence
            ),
        )

    # Hero verdict: what each model is better at, in plain words. Phones show
    # a short form built from the same wins, so the two always agree.
    phrases: tuple[list[str], list[str]] = ([], [])
    short_phrases: tuple[list[str], list[str]] = ([], [])
    best_for: tuple[list[str], list[str]] = ([], [])
    for side in (0, 1):
        other = 1 - side
        if "price" in wins[side]:
            price_ratio = totals[other] / max(totals[side], 1)
            phrase = _price_phrase(price_ratio)
            if phrase:
                phrases[side].append(phrase)
                short_phrases[side].append(cast(str, _short_price_phrase(price_ratio)))
                best_for[side].append("low cost")
        if "context" in wins[side]:
            ratio = cast(int, contexts[side]) / max(cast(int, contexts[other]), 1)
            # Round down, and leave small differences out of the verdict.
            times = int(ratio)
            if ratio >= 1.25:
                if times in _NUMBER_WORDS:
                    phrases[side].append(f"reads {_NUMBER_WORDS[times]} times more context")
                    short_phrases[side].append(f"has {times}× the context")
                else:
                    phrases[side].append("reads more context")
                    short_phrases[side].append("has more context")
                best_for[side].append("long documents")
        if "ttft" in wins[side]:
            phrases[side].append("starts answering sooner")
            short_phrases[side].append("answers sooner")
        if "throughput" in wins[side]:
            phrases[side].append("generates faster")
            short_phrases[side].append("generates faster")
        # "Speed" only when the other model wins neither speed row.
        speed_rows = {"ttft", "throughput"}
        if speed_rows & set(wins[side]) and not speed_rows & set(wins[other]):
            best_for[side].append("speed")
    sentences, short_sentences = (
        [
            f"{_hero_model_name(model)} {_join_phrases(found)}."
            for model, found in zip(models, found_phrases, strict=True)
            if found
        ]
        for found_phrases in (phrases, short_phrases)
    )
    if any(best_for):
        # A summary row under the prices: what each model is the better pick for.
        rows.insert(
            1 if rows and rows[0]["key"] == "price" else 0,
            {
                "key": "best",
                "label": "Best for",
                "left": cell(_join_phrases(best_for[0]).capitalize()) if best_for[0] else cell(""),
                "right": cell(_join_phrases(best_for[1]).capitalize()) if best_for[1] else cell(""),
            },
        )
    return {
        "rows": rows,
        "verdict": (" ".join(sentences) + " One API key runs both.") if sentences else "",
        "verdict_short": " ".join(short_sentences),
    }


def _model_comparison_faq_items(
    left: Model,
    right: Model,
    *,
    comparison: Mapping[str, object],
) -> tuple[tuple[str, str], ...]:
    items: list[tuple[str, str]] = []
    names = (_comparison_model_name(left), _comparison_model_name(right))
    left_name, right_name = names
    answer = " ".join(cast(Sequence[str], comparison["summary_sentences"]))
    if answer:
        if (left.id, right.id) == _GEMMA_CODING_PAIR:
            answer += (
                " With one TrustedRouter API key, give each model the same coding task. "
                "Check whether its patch passes your tests and its tool calls succeed."
            )
        items.append((f"Which should I use, {left_name} or {right_name}?", answer))

    prices = [
        (name, price)
        for name, price in zip(names, (comparison["left_price"], comparison["right_price"]), strict=True)
        if price is not None
    ]
    if prices:
        question = (
            f"How much does {prices[0][0]} cost on TrustedRouter?" if len(prices) == 1
            else f"Is {left_name} or {right_name} cheaper?"
        )
        costs = " and ".join(f"{price} for {name}" for name, price in prices)
        items.append((
            question,
            f"At the lowest listed TrustedRouter rates, 1M input + 1M output tokens cost about {costs}.",
        ))
    evidence = cast(tuple[Mapping[str, object], Mapping[str, object]], comparison["evidence"])
    timings = [
        (name, item["fastest_ttft_ms"])
        for name, item in zip(names, evidence, strict=True)
        if item["fastest_ttft_ms"] is not None
    ]
    if len(timings) == 1:
        name, milliseconds = timings[0]
        items.append((
            f"What is the measured time to first token for {name}?",
            f"Across recently sampled routes for {name}, the lowest median time to first token was {milliseconds} ms.",
        ))
    elif timings:
        results = " and ".join(f"{ms} ms for {name}" for name, ms in timings)
        items.append((
            f"Is {left_name} or {right_name} faster?",
            f"Across recently sampled routes, the lowest median time to the first token was {results}.",
        ))
    items.append((f"Can I test {left_name} and {right_name} with the same API?", _same_api_answer(left, right)))
    return tuple(items)


def _takes_decisions(model: Model) -> bool:
    # Authorize drives ANY chat model on the decide route (the gateway prompts it
    # and verifies the answer), tuned for it or not.
    return offers_chat(model) or model.supports_decide


def _same_api_answer(left: Model, right: Model) -> str:
    # This was "change only the model id" for every pair, which is a 400 when
    # one is a decision model and the call is chat. Two attempts to say which
    # call each pair DOES share (by capability flag, then by output medium) each
    # denied a route some pair really has: a chat model that also makes images,
    # beside an image model. So it claims only what the flags prove -- both
    # chat, or both take decisions -- and otherwise promises nothing either way.
    if offers_chat(left) and offers_chat(right):
        return (
            "Yes. Use the same OpenAI-compatible TrustedRouter base URL and API key, "
            f"then change only the model id between {left.id} and {right.id}. This makes "
            "side-by-side evals possible without maintaining two provider integrations."
        )
    if _takes_decisions(left) and _takes_decisions(right):
        answer = (
            f"Yes. Both take the same request on POST {DECIDE_PATH}, with the same "
            "TrustedRouter base URL and API key, so a side-by-side eval changes only the "
            f"model id between {left.id} and {right.id}."
        )
        without_chat = [model_display_name(model) for model in (left, right) if not offers_chat(model)]
        if len(without_chat) == 1:
            answer += f" {without_chat[0]} does not take chat requests."
        return answer
    return (
        "Both use the same TrustedRouter base URL and API key. At least one of them is not "
        "a chat model, so the request can differ as well as the model id: the API docs "
        "list the route for each kind of model."
    )


def _comparison_summary_sentences(
    left: Model,
    right: Model,
    *,
    left_total: int,
    right_total: int,
    left_routes: int,
    right_routes: int,
    left_measured: int | None,
    right_measured: int | None,
) -> tuple[str, ...]:
    """The comparison verdict, one sentence per item.

    Kept apart so a caller never looks for a sentence end in the joined text: a
    model name such as "Acme Inc. Llama" or "Dr. Llama 70B" has one inside it.
    """
    # Group advantages by model so one name is not repeated for every metric.
    # A tie or absent route/measurement must never become a claimed winner.
    advantages: tuple[list[str], list[str]] = ([], [])
    notes: list[str] = []
    if left_routes and right_routes and left_total > 0 and right_total > 0:
        if left_total == right_total:
            notes.append("Both models cost the same per 1M input + 1M output tokens.")
        else:
            advantages[0 if left_total < right_total else 1].append(
                "the lower price per 1M input + 1M output tokens"
            )
    if left_routes != right_routes:
        # Provider fallback needs a second route; one route against none is
        # only the option to pay through TrustedRouter.
        advantages[0 if left_routes > right_routes else 1].append(
            "more providers to fall back on" if max(left_routes, right_routes) > 1
            else "a route you can pay for with TrustedRouter credits"
        )
    elif left_routes == 1:
        notes.append("Each model is served by one provider.")
    elif left_routes:
        notes.append(f"Each model is served by {_count_word(left_routes)} providers, so requests can fall back.")
    if left.context_length and right.context_length:
        if left.context_length == right.context_length:
            notes.append(f"Both models have a {left.context_length:,}-token context window.")
        else:
            larger, smaller = sorted((left.context_length, right.context_length), reverse=True)
            advantages[0 if left.context_length == larger else 1].append(
                f"the larger context window ({larger:,} vs {smaller:,} tokens)"
            )
    if left_measured is not None and right_measured is not None:
        if left_measured == right_measured:
            notes.append("Both models had the same median time to first token on their fastest sampled routes.")
        else:
            advantages[0 if left_measured < right_measured else 1].append(
                "the shorter median time to first token on its fastest sampled route"
            )
    sentences = []
    for model, metrics in zip((left, right), advantages, strict=True):
        if metrics:
            joined = metrics[0] if len(metrics) == 1 else ", ".join(metrics[:-1]) + " and " + metrics[-1]
            sentences.append(f"{_comparison_subject_name(model)} has {joined}.")
    return (*sentences, *notes)


def _cheapest_total_microdollars(model: Model) -> int:
    endpoints = endpoints_for_model(model.id)
    priced_endpoints = [endpoint for endpoint in endpoints if endpoint.usage_type == "Credits"]
    if not priced_endpoints:
        priced_endpoints = endpoints
    totals = [
        endpoint.prompt_price_microdollars_per_million_tokens
        + endpoint.completion_price_microdollars_per_million_tokens
        for endpoint in priced_endpoints
        if endpoint.prompt_price_microdollars_per_million_tokens
        or endpoint.completion_price_microdollars_per_million_tokens
    ]
    if totals:
        return min(totals)
    return (
        model.prompt_price_microdollars_per_million_tokens
        + model.completion_price_microdollars_per_million_tokens
    )


def _privacy_summary(model: Model) -> str:
    endpoints = _credits_endpoints(endpoints_for_model(model.id))
    if any(endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL) for endpoint in endpoints):
        return "has Verified route (E2EE + ZDR)"
    if any(endpoint_confidential_compute(endpoint) for endpoint in endpoints):
        return "has provider TEE claim"
    if any(endpoint_zero_data_retention(endpoint) is True for endpoint in endpoints):
        return "has ZDR route"
    return "provider posture varies"


def _provider_model_rows(provider_slug: str, *, test_mode: bool = False) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for model in _public_models_for_seo():
        endpoints = [
            endpoint
            for endpoint in _credits_endpoints(endpoints_for_model(model.id))
            if listing_provider(endpoint) == provider_slug
        ]
        if not endpoints:
            continue
        speech = SPEECH_MODELS.get(model.id)
        transcription = TRANSCRIPTION_MODELS.get(model.id)
        media = model_kind(model) in ("image", "video") and (
            media_price(model, [provider_slug]) is not None
            or not any(
                endpoint.prompt_price_microdollars_per_million_tokens
                or endpoint.completion_price_microdollars_per_million_tokens
                for endpoint in endpoints
            )
        )
        rows.append(
            {
                "id": model.id,
                "name": model_display_name(model),
                "uncensored": bool(model_search_aliases(model.id, model.name)),
                "media": media,
                "sponsored": (provider_slug, model.id) in SPONSORED_PROVIDER_MODELS and all(
                    endpoint.prompt_price_microdollars_per_million_tokens == 0
                    and endpoint.completion_price_microdollars_per_million_tokens == 0
                    for endpoint in endpoints
                ),
                "detail_href": f"/models/{model.id}",
                "benchmarks_href": (
                    f"/models/{model.id}/benchmarks" if scores_for_model(model.id) else None
                ),
                "providers_href": (
                    f"/models/{model.id}/providers" if len(endpoints) >= 2 else None
                ),
                "pricing_href": (
                    f"/models/{model.id}/pricing" if len(endpoints) >= 2 else None
                ),
                "context_length": f"{model.context_length:,}",
                "speech": speech_metadata(model.id) if speech else None,
                "transcription": transcription_metadata(model.id) if transcription else None,
                "endpoint_count": len(endpoints),
                "retention_policies": [
                    retention for endpoint in endpoints
                    if (retention := endpoint_retention_metadata(endpoint)) is not None
                ],
                "fetch": fetch_metadata() if model.id == FETCH_MODEL_ID else None,
                "prompt_price": (media_price(model, [provider_slug]) or "Not published") if media else fetch_price_label() if model.id == FETCH_MODEL_ID else transcription.price_label if transcription else speech.non_token_price_label if speech and not speech.token_billed else _endpoint_price_range(
                    endpoints,
                    "prompt_price_microdollars_per_million_tokens",
                ),
                "cached_prompt_price": "Not applicable" if media or speech or transcription or model.id == FETCH_MODEL_ID else _cached_prompt_price_range(endpoints),
                "summary_batch_price": (
                    _summary_batch_price(endpoints[0])
                    if provider_slug == "byteplus" and len(endpoints) == 1 and model.supports_chat and not media
                    else None
                ),
                # Token-priced chat rows only: the provider hero's "from" price.
                "min_prompt_microdollars": (
                    None
                    if model.id == FETCH_MODEL_ID
                    or media
                    or model.supports_embeddings
                    or model.supports_rerank
                    or (model.supports_decide and not model.supports_chat)
                    or transcription
                    or (speech and not speech.token_billed)
                    else min(endpoint.prompt_price_microdollars_per_million_tokens for endpoint in endpoints)
                ),
                "completion_price": "Included" if media or transcription or (speech and not speech.token_billed) or model.id == FETCH_MODEL_ID else _endpoint_price_range(
                    endpoints,
                    "completion_price_microdollars_per_million_tokens",
                ),
            }
        )
    return sorted(rows, key=lambda row: str(row["id"]))


# Makers' names, keyed by the author prefix of the model id. A maker without its
# own provider entry is published under this name, or under its prefix as the
# id spells it.
_BRAND_DISPLAY_NAMES: dict[str, str] = {
    "trustedrouter": "TrustedRouter",
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "google": "Google",
    "meta-llama": "Meta",
    "mistralai": "Mistral AI",
    "moonshotai": "Moonshot AI",
    "z-ai": "Z.AI",
    "deepseek": "DeepSeek",
    "qwen": "Qwen",
    "x-ai": "xAI",
    "minimax": "MiniMax",
    "thedrummer": "TheDrummer",
    "arcee-ai": "Arcee AI",
    "stepfun": "StepFun",
    "bytedance": "ByteDance",
    "xiaomi": "Xiaomi",
    "nousresearch": "Nous Research",
    "aisingapore": "AI Singapore",
    "baichuan": "Baichuan",
    "bsc-lt": "BSC-LT",
    "gryphe": "Gryphe",
    "ibm-granite": "IBM",
    "inclusionai": "inclusionAI",
    "intel": "Intel",
    "jetbrains": "JetBrains",
    "meituan-longcat": "Meituan LongCat",
    "meta": "Meta",
    "microsoft": "Microsoft",
    "nvidia": "NVIDIA",
    "openbmb": "OpenBMB",
    "openpipe": "OpenPipe",
    "pixverse": "PixVerse",
    "sao10k": "Sao10K",
    "shengshu": "ShengShu",
    "swiss-ai": "Swiss AI",
    "undi95": "Undi95",
    "yutori": "Yutori",
}


def _model_json_ld(
    settings: Settings,
    model: Model,
    site_url: str,
    *,
    faq_items: Sequence[tuple[str, str]] = (),
) -> str:
    """Build the Service/Offer JSON-LD blob for the model detail page.

    Returns a JSON string ready to be injected into a
    `<script type="application/ld+json">` tag.

    Price: cheapest prompt rate across this model's endpoints, expressed
    as USD per million tokens, matching the unit the page itself displays.
    """
    return _json_ld_graph(
        settings,
        _breadcrumb_node(
            settings,
            (("Home", "/"), ("Models", "/models"), (model_display_name(model), f"/models/{model.id}")),
        ),
        _model_service_node(settings, model, site_url),
        _faq_node(faq_items),
    )


def _alias_offers(model: Model) -> list[Model | ModelEndpoint]:
    """What a request naming this alias can be billed at.

    Empty for every other model, and when the prices depend on the request.
    Polyphemus is a model of its own: without its route it is not on sale."""
    if model.id not in META_MODEL_IDS or model.id in VARIABLE_PRICE_META_MODEL_IDS | {POLYPHEMUS_MODEL_ID}:
        return []
    if model.prompt_price_microdollars_per_million_tokens:
        return [model]
    offers = meta_price_offers(model.id)
    # A free pool has routes, but nothing to bill.
    return offers if any(offer.prompt_price_microdollars_per_million_tokens for offer in offers) else []


def _alias_price_texts(offers: Sequence[Model | ModelEndpoint]) -> tuple[str, str]:
    prompt, completion = (
        _price_values_range(meta_price_range(offers, attr))
        for attr in (
            "prompt_price_microdollars_per_million_tokens",
            "completion_price_microdollars_per_million_tokens",
        )
    )
    return prompt, completion


def _model_service_node(settings: Settings, model: Model, site_url: str) -> dict[str, object]:
    eci = epoch_eci(model.id)
    endpoints = _credits_endpoints(endpoints_for_model(model.id))
    prompt_prices = [
        ep.prompt_price_microdollars_per_million_tokens
        for ep in endpoints
        if ep.prompt_price_microdollars_per_million_tokens > 0
    ]
    if not prompt_prices and model.id in META_MODEL_IDS:
        cheapest_micro_per_m, _highest = meta_price_range(
            _alias_offers(model), "prompt_price_microdollars_per_million_tokens"
        )
    elif not prompt_prices:
        cheapest_micro_per_m = model.prompt_price_microdollars_per_million_tokens
    else:
        cheapest_micro_per_m = min(prompt_prices)
    cheapest_usd_per_m = cheapest_micro_per_m / MICRODOLLARS_PER_DOLLAR
    # The brand is the publisher the page names; its logo only comes with the
    # maker's own provider entry, and a model id that names no maker has none.
    publisher = _model_publisher(model)
    brand: dict[str, object] = {"@type": "Brand", "name": publisher.name}
    if publisher.slug is not None:
        brand["logo"] = _absolute_url(settings, provider_logo_url(publisher.slug))
    display_name = model_display_name(model)
    return {
        "@type": "Service",
        "name": display_name,
        "description": (
            f"{display_name} via TrustedRouter. Prepaid reranking through POST /v1/rerank; "
            "pricing shown is USD per million input tokens."
            if model.supports_rerank else
            f"{display_name} via TrustedRouter. Pricing shown is USD per million prompt tokens for choosing "
            "the model; the chosen model is billed separately."
            if model.id == POLYPHEMUS_MODEL_ID else
            f"{display_name} via TrustedRouter. Pay-per-token API; pricing "
            f"shown is USD per million prompt tokens (cheapest provider). "
            + (
                "Output tokens are free."
                if _sells_only_decisions(model)
                and endpoints
                and not any(ep.completion_price_microdollars_per_million_tokens for ep in endpoints)
                else "Output tokens billed separately at the endpoint's published rate."
            )
        ) + (f" Epoch AI's Epoch Capabilities Index: {eci.score} ({eci.retrieved})." if eci else ""),
        "url": site_url,
        "serviceType": "AI model routing API",
        "provider": {
            "@type": "Organization",
            "name": "TrustedRouter",
            "url": f"https://{settings.trusted_domain}/",
        },
        **({"brand": brand} if publisher.name is not None else {}),
        "areaServed": "Worldwide",
        # An alias that can state no price has no offer: 0 would read as free.
        **({} if model.id in META_MODEL_IDS and not cheapest_micro_per_m else {"offers": {
            "@type": "Offer",
            "price": f"{cheapest_usd_per_m:.6f}",
            "priceCurrency": "USD",
            "availability": "https://schema.org/InStock",
            "url": site_url,
            "priceSpecification": {
                "@type": "UnitPriceSpecification",
                "price": f"{cheapest_usd_per_m:.6f}",
                "priceCurrency": "USD",
                "unitCode": "E37",  # UN/CEFACT code for "kilo" — closest
                "unitText": "per million prompt tokens",
            },
        }}),
    }


def _endpoint_price_values(endpoints: Sequence[ModelEndpoint], attr: str) -> list[int]:
    """Only show zero when the pinned contract makes it authoritative."""
    values = []
    for endpoint in endpoints:
        value = getattr(endpoint, attr)
        free_output = (
            value == 0
            and attr == "completion_price_microdollars_per_million_tokens"
            and (
                (endpoint.provider, endpoint.model_id) in INPUT_ONLY_PROVIDER_MODELS
                or _sells_only_decisions(MODELS.get(endpoint.model_id))
            )
        )
        if value > 0 or free_output or (
            value == 0 and (endpoint.provider, endpoint.model_id) in SPONSORED_PROVIDER_MODELS
        ):
            values.append(value)
    return values


def _endpoint_price_range(endpoints: Sequence[ModelEndpoint], attr: str) -> str:
    values = _endpoint_price_values(endpoints, attr)
    if not values:
        return _price(0)
    return _price_values_range(values, include_zero=True)


def _price_values_range(values: Sequence[int], *, include_zero: bool = False) -> str:
    low = min(values)
    high = max(values)

    def formatted(value: int) -> str:
        if include_zero and value == 0:
            return "$0/1M"
        return _price(value)

    if low == high:
        return formatted(low)
    return f"{formatted(low)} to {formatted(high)}"


def _price(microdollars_per_million: int, *, include_zero: bool = False) -> str:
    if microdollars_per_million < 0 or (microdollars_per_million == 0 and not include_zero):
        return "selected route"
    value = Decimal(microdollars_per_million) / Decimal(MICRODOLLARS_PER_DOLLAR)
    return f"${value.normalize():f}/1M"
