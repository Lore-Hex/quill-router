"""Static catalog data: hand-authored providers, model/endpoint dataclasses,
privacy-tier + orchestration constants, and default model orders.

Extracted from catalog.py (#38). Pure data + dataclasses — depends only on the
pricing types (PriceTier), never on the live MODELS/MODEL_ENDPOINTS registries
(built at import time in catalog.py from this data + the ingested snapshot).
catalog.py re-exports these names for backward compatibility.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, TypedDict

from trusted_router.polyphemus import MODEL_ID as POLYPHEMUS_MODEL_ID
from trusted_router.pricing import PriceTier
from trusted_router.provider_contracts import TINFOIL_DECISIONS


def _utc_now() -> datetime:
    """The instant catalog freshness is judged at; tests pin it."""
    return datetime.now(UTC)


@dataclass(frozen=True)
class Provider:
    slug: str
    name: str
    supports_chat: bool = True
    supports_messages: bool = False
    supports_embeddings: bool = False
    supports_rerank: bool = False
    supports_prepaid: bool = False
    supports_byok: bool = True
    attested_gateway: bool = True
    # Conservative default: assume an upstream provider stores request /
    # response content unless we've VERIFIED otherwise from its published
    # policy. Overclaiming privacy (labelling a storing/training provider
    # as "no-store") is the one thing a verifiable-privacy product must
    # never do — so the floor is "assume stored", and providers earn a
    # higher tier only with an explicit, cited flag below.
    stores_content: bool = True
    provider_zero_data_retention: bool | None = None
    # Some upstream privacy agreements apply only to TrustedRouter's managed
    # provider account. Keep that distinct from provider-wide ZDR so customer
    # BYOK credentials never inherit contractual controls they may not have.
    prepaid_zero_data_retention: bool = False
    prepaid_zero_data_retention_effective_on: str | None = None
    provider_confidential_compute: bool | None = None
    provider_e2ee: bool | None = None
    provider_policy: str = (
        "No public zero-retention, confidential-compute, or provider-side "
        "end-to-end-encryption claim is tracked yet."
    )
    provider_policy_url: str | None = None
    provider_headquarters_country: str | None = None
    renewable_energy_inference: bool = False
    energy_policy_url: str | None = None
    internal_only: bool = False


PRIVACY_TIER_STANDARD = 0  # no tracked posture (would store content)

PRIVACY_TIER_NO_STORE = 1  # does not store request/response content

PRIVACY_TIER_ZERO_RETENTION = 2  # contractual / policy zero data retention

PRIVACY_TIER_CONFIDENTIAL = 3  # verified compute + provider-side e2ee + explicit ZDR, not the vendor

PRIVACY_TIER_TRUSTED = 4  # Confidential plus TrustedRouter's curated operator assessment

# This is an explicit product allowlist, not inferred from a provider's own
# security claims. Adding an operator requires a separate physical-security
# and operating-history review; technical Confidential eligibility still applies.
TRUSTED_PROVIDER_ORDER = ("tinfoil", "privatemode", "maple")
TRUSTED_PROVIDER_SLUGS = frozenset(TRUSTED_PROVIDER_ORDER)

PRIVACY_TIER_ALIASES: dict[str, int] = {
    "open": PRIVACY_TIER_STANDARD,
    "standard": PRIVACY_TIER_STANDARD,
    "any": PRIVACY_TIER_STANDARD,
    "no_store": PRIVACY_TIER_NO_STORE,
    "no-store": PRIVACY_TIER_NO_STORE,
    "nostore": PRIVACY_TIER_NO_STORE,
    "zdr": PRIVACY_TIER_ZERO_RETENTION,
    "zero_retention": PRIVACY_TIER_ZERO_RETENTION,
    "zero-retention": PRIVACY_TIER_ZERO_RETENTION,
    "verified": PRIVACY_TIER_CONFIDENTIAL,
    "confidential": PRIVACY_TIER_CONFIDENTIAL,
    "trusted": PRIVACY_TIER_TRUSTED,
    "e2e": PRIVACY_TIER_CONFIDENTIAL,
    "e2ee": PRIVACY_TIER_CONFIDENTIAL,
    "max": PRIVACY_TIER_CONFIDENTIAL,
    "maximum": PRIVACY_TIER_CONFIDENTIAL,
}

PRIVACY_TIER_LABELS: dict[int, str] = {
    PRIVACY_TIER_STANDARD: "Open",
    PRIVACY_TIER_NO_STORE: "No-store",
    PRIVACY_TIER_ZERO_RETENTION: "Zero retention",
    PRIVACY_TIER_CONFIDENTIAL: "Verified",
    PRIVACY_TIER_TRUSTED: "Trusted",
}

# provider_headquarters_country records the legal home of the entity that
# OPERATES the API endpoint TrustedRouter routes to, as an ISO 3166-1 alpha-2
# code, taken from that entity's own published terms, privacy policy, or
# regulatory filing. Each provider below carries a comment with the entity name
# and the source URL the code was read from.
#
# Three rules keep this field honest:
#   1. It is a jurisdiction signal about the operator, NOT a data-residency or
#      processing-location claim. A US operator may still serve a request from
#      hardware outside the US, and an EU-registered operator may not.
#   2. It is separate from where the MODEL was built. Model-creator countries
#      live in MODEL_ORIGINS below, and the two disagree often (Chinese-origin
#      open weights served by a Singapore or US operator, for example).
#   3. None means "checked and not established", never "unknown, assume the
#      convenient answer". provider.jurisdiction filtering treats a missing
#      country as a non-match, so leaving it None is the conservative outcome;
#      every None is recorded in PROVIDER_JURISDICTION_UNVERIFIED with what was
#      checked, and tests fail on a provider that is in neither state.
PROVIDER_JURISDICTION_US = "US"

PROVIDER_JURISDICTION_CA = "CA"

PROVIDER_JURISDICTION_CN = "CN"

PROVIDER_JURISDICTION_DE = "DE"

PROVIDER_JURISDICTION_FR = "FR"

PROVIDER_JURISDICTION_GB = "GB"

PROVIDER_JURISDICTION_IL = "IL"

PROVIDER_JURISDICTION_KR = "KR"

PROVIDER_JURISDICTION_NL = "NL"

PROVIDER_JURISDICTION_SE = "SE"

PROVIDER_JURISDICTION_SG = "SG"

PROVIDER_JURISDICTION_SK = "SK"

# Providers whose operating entity TrustedRouter checked and could not pin down.
# The value records what was read and why it was not enough, so the next audit
# starts where this one stopped instead of repeating it. Keys must be provider
# slugs whose provider_headquarters_country is None.
PROVIDER_JURISDICTION_UNVERIFIED: dict[str, str] = {
    "openuncensored": (
        "Checked openuncensored.com/terms and /privacy on 2026-12-29. The terms specify "
        "governing law, not the legal home of the operator. Excluded from country filters."
    ),
    "general-reasoning": (
        "Checked platform.gr.inc and www.gr.inc/releases/relic on 2026-12-17. Both name General Reasoning "
        "but neither identifies the API operator's legal headquarters. Excluded from country filters."
    ),
    "fish-audio": "Checked fish.audio/terms/ and its registered address for Hanabi AI Inc. in Delaware. Operating headquarters and audio processing residency are not verified.",
    "juice": "Checked the Juice design API documentation at tryjuice.ai/platform/docs/errors-and-limits. We have not verified the provider's legal headquarters.",
    "maple": (
        "Checked maple.ai/privacy and maple.ai/terms on 2026-10-28. They name "
        "Maple Privacy Labs Inc.; the pilot has not established the contracting "
        "entity's headquarters or inference residency. No country-filter claim."
    ),
    "hixtube": (
        "Checked the operator's Neocloud-in-a-Box repository and pilot runbook. "
        "The Hixtube brand and separate hosting project are defined, but the "
        "contracting legal entity is not yet declared. The Finland GPU location "
        "does not establish headquarters; excluded from corporate jurisdiction filters."
    ),
    "fortanix": (
        "Checked the operator-supplied POC catalog and conformance report. "
        "The contracting entity is not established; the November 10 Santa Clara "
        "inference declaration does not establish headquarters. No corporate country filter claim."
    ),
    "zro": (
        "Checked zro.moonmath.ai/docs/privacy and its API documentation. These "
        "declare EU/US inference placement but do not establish the API operator's "
        "headquarters country. Excluded from corporate jurisdiction filters."
    ),
    "hyperbolic": (
        "Checked hyperbolic.ai/docs and the current OpenAPI specification. The "
        "inference account and contracting operator jurisdiction are not yet "
        "verified; the supplied credential is rejected. Excluded from jurisdiction filters."
    ),
    "abliteration": (
        "Checked abliteration.ai/data-handling and docs.abliteration.ai. They declare "
        "US inference by default, but the operating entity's "
        "headquarters country has not been independently verified. Excluded from jurisdiction filters."
    ),
    "abliterate": (
        "Checked abliterate.ai/docs and abliterate.ai/terms. Neither identifies "
        "a legal operating entity or headquarters country, and the terms refer "
        "to an unnamed upstream inference provider. Excluded from jurisdiction filters."
    ),
    "telluvian": (
        "Checked Telluvian's product and privacy pages for selector integration; "
        "the contracting operator's jurisdiction has not been verified. Excluded from US/EU filters."
    ),
    **{
        slug: (
            "Checked the provider API and product documentation, but the "
            "contracting API operator's incorporation country has not yet been "
            "established from first-party legal terms. Jurisdiction filters "
            "therefore exclude this route."
        )
        for slug in (
            "aion-labs",
            "akashml",
            "arcee",
            "byteplus",
            "baidu",
            "darkbloom",
            "fal",
            "huggingface",
            "inception",
            "krea",
            "liquid",
            "lithosai",
            "particle",
            "primalabs",
            "mancer",
            "modal",
            "perceptron",
            "perceptron-inc",
            "perplexity",
            "reka",
            "riverflow",
            "poolside",
            "sail-research",
            "sakana",
            "sambanova",
            "tencent",
        )
    },
    "phala": (
        "Checked phala.com/terms (names Hashforest Technology LLC, California "
        "law) and redpill.ai/terms for api.redpill.ai, the endpoint TrustedRouter "
        "routes to: its body names Hashforest Technology Pte. Ltd while its "
        "footer reads Hashforest Technology LLC. A US-suffix and a "
        "Singapore-suffix entity name for the same service cannot both be the "
        "operator, so no country is recorded until Phala publishes one name."
    ),
    "engy": (
        "Checked engy.ai, engy.ai/terms, and engy.ai/privacy: no legal entity, "
        "registered address, or governing-law clause appears on any of them. "
        "Third-party coverage ties Engy to a Bittensor subnet operated by a team "
        "called Hanlin AI, with no incorporation record located."
    ),
    "relace": (
        "Checked relace.ai, docs.relace.ai, and the linked legal pages. The "
        "public material does not identify the API operator's incorporation "
        "country, so jurisdiction filters conservatively exclude this route."
    ),
    "recraft": (
        "Checked recraft.ai legal terms and privacy pages. They publish a US "
        "mailing address and New York governing law, but do not identify the "
        "API operator's legal entity or incorporation country."
    ),
    "novita": (
        "Checked Novita's terms (Delaware law, no operating entity named) and, on "
        "2026-11-21, Novita's own incident notice: from 2026-05-28 to 2026-11-11 a "
        "routing configuration issue forwarded MiniMax requests to MiniMax's "
        "official API instead of Novita-hosted infrastructure. Where Novita "
        "processes a request is therefore not trusted as US; jurisdiction "
        "filters conservatively exclude this route."
    ),
    "typesafe": (
        "Checked docs.typesafe.ai/legal, the privacy policy and the data "
        "processing addendum (2026-09-19). All three name TypeSafe AI, Inc. as "
        "the operator, but none gives a postal address, a country, or a home "
        "governing law; the addendum's Irish and Swiss clauses are the standard "
        "transfer terms, not a headquarters. Jurisdiction filters therefore "
        "exclude this route."
    ),
}


# Jurisdiction and privacy controls that already exist. Reuse these; a second
# mechanism for the same rule is a second thing to keep true:
#   * US_PROVIDER_ONLY_MODEL_IDS (below) is the request-time rule that pins
#     OpenPatcher, Athena and Liberty 4.x ids to US-operated providers. routing.py turns a
#     match into provider_jurisdiction=US on the request.
#   * The provider.jurisdiction request preference in routing.py filters
#     candidate endpoints against provider_headquarters_country. It accepts only
#     'us' today; new codes here do not widen the API on their own.
#   * EU_MODEL_ID ("trustedrouter/eu") and EU_FOCUSED_PROVIDER_ORDER carry the
#     EU-focused provider preference. That order is a routing preference, not a
#     claim that every provider in it is EU-based.
#   * PRIVACY_TIER_* plus Provider.stores_content and the ZDR, confidential-
#     compute, and E2EE flags carry retention and confidentiality posture.
#     Jurisdiction is orthogonal: a US operator can be Open tier and a
#     non-US operator can be ZDR.
#   * MODEL_ORIGINS (end of file) carries model-creator countries. Do not read a
#     provider's country as its models' origin, or the reverse.


@dataclass(frozen=True)
class ModelProviderPrivacyOverride:
    privacy_tier: int
    stores_content: bool | None = None
    provider_zero_data_retention: bool | None = None
    provider_confidential_compute: bool | None = None
    provider_e2ee: bool | None = None
    provider_policy: str | None = None
    provider_policy_url: str | None = None


# Audited 2026-07-27 against Venice's live catalog and attestation evidence.
# Venice's labels are not accepted as hardware proof: no current route exposes
# a client-verifiable chain from the live TLS key through immutable source and
# hardware measurements to committed model weights. Any new Venice route
# therefore defaults to Open. The model-level list below records only
# Venice's separate, policy-backed "Private" retention claim.
_VENICE_PRIVATE_MODEL_IDS = frozenset(
    {
        "qwen/qwen3-235b-a22b-thinking-2507",
        "qwen/qwen3.5-9b",
        "qwen/qwen3.6-27b",
        "z-ai/glm-4.6",
        "z-ai/glm-4.7",
        "z-ai/glm-4.7-flash",
        "z-ai/glm-5",
        "z-ai/glm-5.1",
        "z-ai/glm-5.2",
    }
)
_VENICE_PRIVATE_POLICY = (
    "Venice's live model catalog marks this exact route private. Venice describes "
    "Private as contract-enforced zero data retention. This is policy-backed, not "
    "hardware-verified. TrustedRouter cannot verify a complete chain from the live "
    "endpoint to immutable source and model weights, so the route is not tracked as "
    "TEE or E2EE and is excluded from trustedrouter/e2e."
)

_PHALA_STANDARD_PASSTHROUGH_PRIVACY_OVERRIDE = ModelProviderPrivacyOverride(
    privacy_tier=PRIVACY_TIER_STANDARD,
    stores_content=True,
    provider_zero_data_retention=False,
    provider_confidential_compute=False,
    provider_e2ee=False,
    provider_policy=(
        "Phala currently serves this model through an upstream-author "
        "pass-through route, not a phala/* Confidential AI endpoint. "
        "TrustedRouter therefore makes no ZDR, confidential-compute, or "
        "E2EE claim for this exact route."
    ),
    provider_policy_url=(
        "https://docs.phala.com/phala-cloud/confidential-ai/"
        "confidential-model/confidential-ai-api"
    ),
)


_MODEL_PROVIDER_PRIVACY_OVERRIDES: dict[tuple[str, str], ModelProviderPrivacyOverride] = {
    ("levanto/sage2", "near-ai"): ModelProviderPrivacyOverride(
        privacy_tier=PRIVACY_TIER_STANDARD,
        stores_content=True,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "NEAR AI forwards Sage 2 decisions to Levanto. Its gateway receipt does not "
            "attest to the inference workload. This route has no verified end-to-end "
            "encryption or zero-retention guarantee."
        ),
        provider_policy_url="https://near.ai/models/levanto/sage2",
    ),
    **{
        (model_id, "openai"): ModelProviderPrivacyOverride(
            privacy_tier=PRIVACY_TIER_STANDARD,
            provider_zero_data_retention=False,
            provider_confidential_compute=False,
            provider_e2ee=False,
            provider_policy=(
                "OpenAI's video generation route is tracked separately from the "
                "managed text account's ZDR posture. TrustedRouter deletes the "
                "generated provider asset after relaying it, but does not claim "
                "provider-side zero retention for Sora video jobs."
            ),
            provider_policy_url="https://developers.openai.com/api/docs/guides/video-generation",
        )
        for model_id in ("openai/sora-2", "openai/sora-2-pro")
    },
    (
        "anthropic/claude-fable-5",
        "*",
    ): ModelProviderPrivacyOverride(
        privacy_tier=PRIVACY_TIER_STANDARD,
        provider_zero_data_retention=False,
        provider_policy=(
            "Claude Fable 5 is available, but it is not "
            "tracked as ZDR for TrustedRouter. It is excluded from "
            "trustedrouter/zdr and provider.min_privacy=zdr routing."
        ),
        provider_policy_url="https://platform.claude.com/docs/en/api/data-retention",
    ),
    (
        "moonshotai/kimi-k2.6",
        "wafer",
    ): ModelProviderPrivacyOverride(
        privacy_tier=PRIVACY_TIER_STANDARD,
        provider_zero_data_retention=False,
        provider_policy=(
            "Wafer withdrew ZDR support for Kimi-K2.6 on 2026-06-26 "
            "(capabilities.zdr.supported=false in their /v1/models) and "
            "retired the route on 2026-09-18. It stays excluded from "
            "trustedrouter/zdr and provider.min_privacy=zdr routing."
        ),
    ),
    **{
        (model_id, "phala"): _PHALA_STANDARD_PASSTHROUGH_PRIVACY_OVERRIDE
        for model_id in (
            "moonshotai/kimi-k3",
            "z-ai/glm-5.2",
            "z-ai/glm-5.3-flash",
        )
    },
    **{
        (model_id, "venice"): ModelProviderPrivacyOverride(
            privacy_tier=PRIVACY_TIER_ZERO_RETENTION,
            provider_zero_data_retention=True,
            provider_policy=_VENICE_PRIVATE_POLICY,
            provider_policy_url="https://venice.ai/privacy",
        )
        for model_id in _VENICE_PRIVATE_MODEL_IDS
    },
}


@dataclass(frozen=True)
class ModelDocumentation:
    description: str
    input_format: str
    output_format: str
    example_input: str
    example_output: str

    def to_dict(self) -> dict[str, str]:
        return {
            "description": self.description,
            "input_format": self.input_format,
            "output_format": self.output_format,
            "example_input": self.example_input,
            "example_output": self.example_output,
        }


@dataclass(frozen=True)
class Model:
    id: str
    name: str
    provider: str
    context_length: int
    upstream_id: str | None = None
    supports_chat: bool = True
    supports_messages: bool = False
    supports_embeddings: bool = False
    supports_rerank: bool = False
    supports_video: bool = False
    # Decision ("System One") models: state + typed questions in, typed
    # answers with probabilities out. No text generation, so output is free
    # and the route bills input tokens only -- the same shape as embeddings.
    supports_decide: bool = False
    supported_parameters: tuple[str, ...] = ()
    input_modalities: tuple[str, ...] = ("text",)
    output_modalities: tuple[str, ...] = ("text",)
    prepaid_available: bool = False
    byok_available: bool = True
    # Headline (low-tier) rates: what /v1/models displays. For
    # tier-aware billing, use `price_tiers` instead and pick the right
    # tier based on the actual prompt token count.
    prompt_price_microdollars_per_million_tokens: int = 0
    completion_price_microdollars_per_million_tokens: int = 0
    published_prompt_price_microdollars_per_million_tokens: int = 0
    published_completion_price_microdollars_per_million_tokens: int = 0
    request_price_microdollars: int = 0
    minimum_charge_microdollars: int = 0
    # Full tier list for context-conditional pricing. Defaults to a
    # single tier matching the headline rates above; the ingest path
    # populates multi-tier values when the snapshot carries them.
    price_tiers: tuple[PriceTier, ...] = ()
    published_price_tiers: tuple[PriceTier, ...] = ()
    hidden_public_metadata: bool = False
    documentation: ModelDocumentation | None = None
    internal_only: bool = False
    # Output-token cap from the source catalog's model row, used when none of
    # the model's routes states its own (ModelEndpoint.max_completion_tokens).
    max_completion_tokens: int | None = None


@dataclass(frozen=True)
class ModelEndpoint:
    id: str
    model_id: str
    provider: str
    usage_type: str
    upstream_id: str | None = None
    supported_parameters: tuple[str, ...] = ()
    # Registry construction fills None from the model for legacy/static routes;
    # ingested routes retain their own declarations instead of the model union.
    input_modalities: tuple[str, ...] | None = None
    prompt_price_microdollars_per_million_tokens: int = 0
    completion_price_microdollars_per_million_tokens: int = 0
    published_prompt_price_microdollars_per_million_tokens: int = 0
    published_completion_price_microdollars_per_million_tokens: int = 0
    request_price_microdollars: int = 0
    price_tiers: tuple[PriceTier, ...] = ()
    published_price_tiers: tuple[PriceTier, ...] = ()
    first_token_timeout_seconds: float | None = None
    completion_timeout_seconds: float | None = None
    stream_idle_timeout_seconds: float | None = None
    catalog_valid_until: datetime | None = None
    # Customer microdollars per million output tokens, including standard markup.
    output_token_price_per_m_by_resolution: dict[str, int] | None = None
    # Host-specific window; 0 preserves the legacy model-window fallback.
    context_length: int = 0
    # Host-specific output-token cap; None when the host states none.
    max_completion_tokens: int | None = None

    def effective_context_length(self, model: Model) -> int:
        """A host may narrow, but never widen, the advertised model window."""
        return min(
            (window for window in (self.context_length, model.context_length) if window > 0),
            default=0,
        )

    @property
    def is_byok(self) -> bool:
        return self.usage_type.lower() == "byok"

    def catalog_is_current(self, *, at: datetime | None = None) -> bool:
        if self.catalog_valid_until is None:
            return True
        current = at or _utc_now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        return current.astimezone(UTC) < self.catalog_valid_until


PROVIDERS: dict[str, Provider] = {
    "telluvian": Provider(
        slug="telluvian",
        name="Telluvian",
        # The TR routing code executes inside our attested gateway; this is
        # distinct from upstream confidential compute, explicitly false below.
        attested_gateway=True,
        supports_chat=False,
        supports_prepaid=True,
        supports_byok=False,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Polyphemus sends the conversation and tool definitions to Telluvian "
            "for model selection. No ZDR or confidential-compute claim is made."
        ),
        provider_policy_url="https://telluvian.ai/privacy",
    ),
    "trustedrouter": Provider(
        slug="trustedrouter",
        name="TrustedRouter",
        supports_messages=True,
        supports_embeddings=False,
        supports_prepaid=True,
        # BYOK attaches to concrete upstream providers. TrustedRouter
        # orchestration aliases may fan out across multiple managed routes, so
        # the pseudo-provider itself is intentionally credits-only.
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_confidential_compute=True,
        provider_e2ee=True,
        provider_policy=(
            "TrustedRouter's attested gateway stores no prompt or output content. "
            "Provider compute policy still depends on the selected upstream route."
        ),
        provider_policy_url="https://trust.trustedrouter.com",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "meta": Provider(
        slug="meta",
        name="Meta",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=True,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "TrustedRouter sends requests through its attested gateway to "
            "Meta Model API directly. Only Standard-tier Muse Spark models are "
            "offered; Meta states these prompts and completions are not used for "
            "training. No-training is not zero retention. This route is not "
            "marked ZDR, confidential-compute, or end-to-end encrypted."
        ),
        provider_policy_url="https://dev.meta.ai/docs/pricing-rate-limits",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "anthropic": Provider(
        slug="anthropic",
        name="Anthropic",
        supports_messages=True,
        supports_prepaid=True,
        provider_zero_data_retention=False,
        provider_policy=(
            "Not currently marked ZDR in TrustedRouter. Anthropic may offer "
            "contracted or account-specific data-retention terms, but this provider "
            "is excluded from trustedrouter/zdr until that posture is reverified."
        ),
        provider_policy_url="https://platform.claude.com/docs/en/api/data-retention",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "openai": Provider(
        slug="openai",
        name="OpenAI",
        supports_embeddings=True,
        supports_prepaid=True,
        provider_zero_data_retention=False,
        # Verified 2026-07-29 against the managed production project:
        # a Responses request with store=true succeeded, then retrieval
        # returned 404. BYOK remains outside this account-scoped flag.
        prepaid_zero_data_retention=True,
        prepaid_zero_data_retention_effective_on="2026-07-28",
        provider_policy=(
            "Contracted Zero Data Retention is active for TrustedRouter's managed "
            "OpenAI account, effective July 28, 2026, and live enforcement was "
            "verified on July 29, 2026. This guarantee applies only to "
            "reviewed TrustedRouter-funded routes; customer BYOK credentials use the "
            "data controls on the customer's own OpenAI organization or project. "
            "The organization and Default project were rechecked on October 28, 2026: "
            "ordinary ZDR, not Private Safety Processing (PSP). PSP retains encrypted "
            "safety records and never qualifies for TrustedRouter's strict ZDR filter. "
            "Models with persistent cache state are also excluded from strict ZDR. "
            "New models do not automatically inherit ZDR approval."
        ),
        provider_policy_url=(
            "https://developers.openai.com/api/docs/guides/your-data"
            "#data-retention-controls-for-abuse-monitoring"
        ),
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "google-ai-studio": Provider(
        slug="google-ai-studio",
        name="Google AI Studio",
        supports_embeddings=True,
        supports_prepaid=True,
        provider_zero_data_retention=False,
        provider_policy=(
            "Not currently marked ZDR in TrustedRouter. Google AI Studio and the "
            "Gemini Developer API have product- and billing-specific data-use terms, "
            "so this route stays outside trustedrouter/zdr."
        ),
        provider_policy_url="https://ai.google.dev/gemini-api/terms",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "google-vertex": Provider(
        slug="google-vertex",
        name="Google Vertex AI",
        supports_prepaid=True,
        supports_byok=True,
        provider_zero_data_retention=False,
        prepaid_zero_data_retention=True,
        prepaid_zero_data_retention_effective_on="2026-07-28",
        provider_policy=(
            "TrustedRouter's managed Vertex AI account is covered by contractual "
            "Zero Data Retention, but eligibility is reviewed per model and feature. "
            "Durable caching was disabled on October 29, 2026 and memory-only caching "
            "verified in four regions. Affected Gemini routes remain excluded from "
            "strict ZDR pending prior data expiration and model-specific review. "
            "Safety-retention and unreviewed "
            "routes are also excluded, even when described upstream as ZDR-aligned. "
            "This guarantee applies only to reviewed TrustedRouter-funded routes. "
            "TrustedRouter does not invoke Google Search or Maps "
            "grounding or Gemini Live session resumption on these routes. Google AI "
            "Studio is classified separately."
        ),
        provider_policy_url=(
            "https://docs.cloud.google.com/vertex-ai/generative-ai/docs/"
            "vertex-ai-zero-data-retention"
        ),
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "cerebras": Provider(
        slug="cerebras",
        name="Cerebras",
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Tracked as provider-ZDR. Cerebras documents zero-retention inference "
            "and ZDR-compliant ephemeral prompt caching that is never persisted."
        ),
        provider_policy_url="https://inference-docs.cerebras.ai/capabilities/prompt-caching",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "deepseek": Provider(
        slug="deepseek",
        name="DeepSeek",
        supports_prepaid=True,
        provider_zero_data_retention=False,
        provider_policy=(
            "Not ZDR. DeepSeek's published privacy policy says prompts/inputs may be "
            "collected and personal data may be used to train or improve machine "
            "learning models and algorithms."
        ),
        provider_policy_url=(
            "https://cdn.deepseek.com/policies/en-US/deepseek-privacy-policy.html?locale=en_US"
        ),
        # DeepSeek's own privacy policy names Hangzhou DeepSeek Artificial
        # Intelligence Co., Ltd., registered in China, as data controller. The
        # endpoint routed to here is api.deepseek.com.
        # https://cdn.deepseek.com/policies/en-US/deepseek-privacy-policy.html
        provider_headquarters_country=PROVIDER_JURISDICTION_CN,
    ),
    "mistral": Provider(
        slug="mistral",
        name="Mistral",
        supports_prepaid=True,
        supports_embeddings=True,
        provider_zero_data_retention=False,
        provider_policy=(
            "TrustedRouter's managed Mistral account has model-training use disabled, "
            "so new input and output sent through TR-funded routes is opted out of model "
            "training. This is not zero data retention: Mistral's published policy says "
            "ordinary API input and output may be retained for 30 rolling days unless "
            "ZDR is separately activated. Customer BYOK accounts keep their own Mistral "
            "privacy settings."
        ),
        provider_policy_url="https://legal.mistral.ai/terms/privacy-policy/",
        # Mistral AI, a French SAS registered at 15 rue des Halles, 75001 Paris,
        # RCS Paris 952 418 325, per its own legal notice.
        # https://legal.mistral.ai/legal-notice
        provider_headquarters_country=PROVIDER_JURISDICTION_FR,
    ),
    "kimi": Provider(
        slug="kimi",
        name="Kimi",
        supports_prepaid=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. Kimi/Moonshot policy source is linked "
            "for users who need to review API retention and processing terms."
        ),
        provider_policy_url="https://platform.kimi.ai/docs/agreement/userprivacy",
        # MOONSHOT AI PTE. LTD., Singapore. The privacy policy linked above --
        # the one governing the routed endpoint api.moonshot.ai -- opens:
        # "Our services are provided and controlled by MOONSHOT AI PTE. LTD.
        # ... in Singapore", and states storage on "secure servers located in
        # Singapore". Verified 2026-08-17 by rendering the page; a plain fetch
        # returns an empty JS shell, which is how an earlier revision of this
        # entry came to record CN from the LAB's about page (Moonshot AI,
        # Beijing) instead of the operator's own policy. The lab is Chinese and
        # is recorded as such in the model-origin map; the operator is not.
        # https://platform.kimi.ai/docs/agreement/userprivacy
        provider_headquarters_country=PROVIDER_JURISDICTION_SG,
    ),
    "zai": Provider(
        slug="zai",
        name="Z.AI",
        supports_prepaid=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. Z.AI/BigModel policy source is linked "
            "for users who need to review API retention and processing terms."
        ),
        provider_policy_url="https://open.bigmodel.cn/usercenter/agreement/privacy",
        # Z.AI's terms of use, published in its developer documentation and
        # covering the api.z.ai service routed to here, name JINGSHENG HENGXING
        # TECHNOLOGY PTE. LTD as the operator of Z.ai; those terms are governed
        # by Singapore law with SIAC arbitration seated in Singapore.
        # https://docs.z.ai/legal-agreement/terms-of-use
        # Jurisdiction nuance: the GLM weights served through it come from the
        # Beijing-headquartered lab behind the Z.ai brand (see MODEL_ORIGINS,
        # where z-ai and zai-org are recorded as CN), and Z.AI's China platform
        # runs under a separate Chinese entity. A user avoiding Chinese
        # jurisdiction should read this SG code as the API operator only.
        provider_headquarters_country=PROVIDER_JURISDICTION_SG,
    ),
    # Together AI hosts a broad open-weight catalog (Llama, DeepSeek
    # incl. DeepSeek-OCR, Qwen, Mixtral) plus image gen (FLUX) and
    # embeddings — categories TR didn't otherwise cover. OpenAI-
    # compatible chat completions at api.together.xyz/v1.
    "together": Provider(
        slug="together",
        name="Together",
        supports_embeddings=True,
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Tracked as provider ZDR. Together documents that inference inputs "
            "and outputs are not stored by default; temporary prompt caching may "
            "be used for performance, and sharing content for training is opt-in."
        ),
        provider_policy_url="https://docs.together.ai/docs/privacy-and-security",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Fireworks AI — OpenAI-compatible serverless inference at
    # api.fireworks.ai/inference/v1. The live account currently exposes a
    # compact high-value set: Kimi, DeepSeek, GLM, and GPT OSS routes.
    "fireworks": Provider(
        slug="fireworks",
        name="Fireworks AI",
        supports_prepaid=True,
        supports_embeddings=True,
        supports_rerank=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. Fireworks publishes "
            "security, privacy, and zero-retention documentation; enable a "
            "contracted ZDR posture before marking this provider as ZDR."
        ),
        provider_policy_url="https://trust.fireworks.ai",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # xAI Grok — OpenAI-compatible chat completions at api.x.ai/v1.
    "grok": Provider(
        slug="grok",
        name="xAI Grok",
        supports_prepaid=True,
        prepaid_zero_data_retention=True,
        prepaid_zero_data_retention_effective_on="2026-11-02",
        provider_policy=(
            "TR-funded routes use TrustedRouter's xAI team with zero data retention "
            "enabled, confirmed by x-zero-data-retention: true on the authenticated "
            "key endpoint. xAI documents no persistence of prompts or outputs under "
            "ZDR; operational metadata may be retained. BYOK is not covered by this "
            "account setting. This is provider ZDR, not confidential compute."
        ),
        provider_policy_url="https://docs.x.ai/developers/faq/security",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Novita — multi-model serverless inference. OpenAI-compatible
    # at api.novita.ai/openai/v1. Hosts DeepSeek, Qwen, Llama,
    # GLM, Kimi (and many more) at competitive rates.
    "novita": Provider(
        slug="novita",
        name="Novita AI",
        supports_prepaid=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. Novita's privacy policy says "
            "personal information is not used for model training; customer-content "
            "processing is governed by customer agreements."
        ),
        provider_policy_url="https://novita.ai/legal/privacy-policy",
        # No country recorded, so jurisdiction filters conservatively exclude
        # this route (see PROVIDER_JURISDICTION_UNVERIFIED). Until 2026-11-21
        # this was US from TrustedRouter's account relationship (operator
        # knowledge, 2026-08-17; Novita's terms only select Delaware law). On
        # 2026-11-21 Novita disclosed that, from 2026-05-28 to 2026-11-11, a
        # routing configuration issue forwarded MiniMax requests sent through
        # Novita to MiniMax's official API instead of Novita-hosted
        # infrastructure, and that MiniMax may have accessed or retained the
        # contents. Novita suspended the affected endpoints. Its processing
        # location therefore cannot be trusted as US, and Novita is kept out of
        # US-only routing, the US presets, Liberty and every US badge.
        provider_headquarters_country=None,
    ),
    # Phala publishes Intel TDX / NVIDIA Confidential Compute evidence and
    # signed request receipts. TrustedRouter does not yet verify that evidence
    # on every request, so Phala must not satisfy the provider-E2EE routing
    # floor until the gateway enforces the complete receipt chain.
    "phala": Provider(
        slug="phala",
        name="Phala",
        supports_prepaid=True,
        supports_embeddings=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_confidential_compute=True,
        provider_e2ee=False,
        provider_policy=(
            "Only the managed Qwen3 Embedding 8B route supports attested sessions "
            "and signed receipt verification. TrustedRouter does not yet verify the complete "
            "receipt chain for Phala chat, so chat routes are excluded from trustedrouter/e2e."
        ),
        provider_policy_url=("https://docs.phala.com/phala-cloud/confidential-ai/verify/overview"),
        # No country recorded: see PROVIDER_JURISDICTION_UNVERIFIED["phala"].
    ),
    # SiliconFlow — Chinese serverless inference with 200+ open-weight
    # models. OpenAI-compatible at api.siliconflow.com/v1.
    "siliconflow": Provider(
        slug="siliconflow",
        name="SiliconFlow",
        supports_prepaid=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. SiliconFlow's privacy policy source "
            "is linked for retention and interaction-data terms."
        ),
        provider_policy_url="https://docs.siliconflow.com/en/legals/privacy-policy",
        # SiliconFlow's international terms of service, covering the
        # siliconflow.com platform whose api.siliconflow.com endpoint is routed
        # to here, name SILICONFLOW TECHNOLOGY PTE. LTD., registered in
        # Singapore; clause 14.1 applies the laws of the Republic of Singapore.
        # https://docs.siliconflow.com/en/legals/terms-of-service
        # Jurisdiction nuance: SiliconFlow's separate China platform on the .cn
        # domain is not this route, and many of the weights served here come from
        # Chinese labs (see MODEL_ORIGINS).
        provider_headquarters_country=PROVIDER_JURISDICTION_SG,
    ),
    # Tinfoil — TEE-attested confidential inference. Verified-no-logs
    # via remote attestation. **Also on-brand for TR's trust story.**
    # OpenAI-compatible at inference.tinfoil.sh/v1.
    "tinfoil": Provider(
        slug="tinfoil",
        name="Tinfoil",
        supports_prepaid=True,
        supports_embeddings=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_confidential_compute=True,
        provider_e2ee=True,
        provider_policy=(
            "Tracked as a confidential inference provider with attested "
            "provider compute and no prompt/output logging claims."
        ),
        provider_policy_url="https://tinfoil.sh/security-and-privacy-faq",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "privatemode": Provider(
        slug="privatemode",
        name="Privatemode",
        supports_prepaid=True,
        supports_embeddings=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_confidential_compute=True,
        provider_e2ee=True,
        provider_policy=(
            "Requests and responses are encrypted between TrustedRouter's enclave "
            "and release-pinned Privatemode workloads after attestation verification. "
            "Verification failures reject the request; there is no plaintext fallback. "
            "Privatemode explicitly states that prompts and responses are not stored "
            "after a request completes and are not used for training. Transient "
            "inference state may remain in a salt-isolated, in-memory prompt cache "
            "inside confidential workers until eviction. "
            "Operational metadata is retained for up to 90 days; per-key token usage "
            "is retained permanently for billing. Cache-routing metadata is visible "
            "to the provider edge. ZDR describes prompt/output retention, not metadata."
        ),
        provider_policy_url=(
            "https://docs.privatemode.ai/security/trust-and-compliance/#data-processing-and-retention"
        ),
        provider_headquarters_country=PROVIDER_JURISDICTION_DE,
    ),
    # Only the scoped Private TEE deployment reviewed in quill-cloud-proxy
    # #1274 and re-pinned in #1279 qualifies. Retention is a separate declaration.
    "near-ai": Provider(
        slug="near-ai",
        name="NEAR AI",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_confidential_compute=True,
        provider_e2ee=True,
        provider_policy=(
            "GLM 5.3 Flash uses TrustedRouter Credits, not a personal NEAR AI key. "
            "TrustedRouter verifies the gateway, Intel TDX and NVIDIA GPU evidence "
            "and the pinned worker before encrypting content to that worker. "
            "It verifies the worker's signature before returning the answer. "
            "NEAR AI says it does not retain raw prompts or outputs. "
            "This covers Private TEE routes, not NEAR AI's Incognito or Attested "
            "Third-Party routes (Cloud Terms section 7.2). ZDR covers content, "
            "not account, billing or operational metadata. Temporary prefix "
            "caches in memory are separated by workspace. These guarantees do not apply "
            "to Sage 2, an Open decision model hosted by Levanto through NEAR AI."
        ),
        provider_policy_url="https://near.ai/",
        # Jasnah, Inc. d/b/a NEAR AI identifies itself as a Delaware
        # corporation in its first-party Acceptable Use Policy.
        # https://near.ai/acceptable-use-policy
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Venice's privacy posture is model-specific. Its Private routes carry a
    # policy-backed ZDR claim, while Anonymized routes may be retained by the
    # downstream model provider. Venice does not currently provide the complete
    # independently verifiable source/hardware/model-weight chain required for
    # TrustedRouter to classify any Venice route as TEE or E2EE.
    "venice": Provider(
        slug="venice",
        name="Venice",
        supports_prepaid=True,
        stores_content=True,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Mixed model-specific posture. TrustedRouter cannot independently verify "
            "a complete chain from a live Venice endpoint through immutable source and "
            "hardware measurements to committed model weights. Venice is therefore "
            "not tracked as confidential or E2EE. Exact routes marked Private in "
            "Venice's live catalog qualify only as policy-backed ZDR through "
            "endpoint-specific records; Anonymized routes do not."
        ),
        provider_policy_url="https://venice.ai/privacy",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Parasail — serverless inference platform. Hosts Llama, Qwen,
    # Gemma 4 family, plus their own quantized variants
    # (parasail-* aliases). OpenAI-compatible at api.parasail.io/v1.
    # No public pricing API — pricing scraper falls back to a static
    # table per family until they expose machine-readable rates.
    "parasail": Provider(
        slug="parasail",
        name="Parasail",
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Tracked as ZDR for serverless and dedicated inference. Parasail documents "
            "no storage or logging of submitted input on those service paths, retention "
            "only while generating and delivering output, and no training on input or "
            "output. Batch service is excluded from this claim; TrustedRouter does not "
            "route Parasail traffic through batch."
        ),
        provider_policy_url=(
            "https://docs.parasail.io/parasail-docs/security-and-account-management/"
            "data-privacy-retention"
        ),
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Lightning AI — Lightning's hosted inference. OpenAI-compatible at
    # lightning.ai/api/v1. Pricing is published per-model in their
    # /v1/models response (input_cost_per_token + output_cost_per_token),
    # which the scraper consumes directly without scraping HTML.
    "lightning": Provider(
        slug="lightning",
        name="Lightning AI",
        supports_prepaid=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. Lightning's general privacy and "
            "security documentation is linked for retention review."
        ),
        provider_policy_url="https://lightning.ai/legal/privacy",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # GMI Cloud — confidential-GPU inference hosted on H100/H200.
    # OpenAI-compatible at api.gmi-serving.com/v1. Pricing is in the
    # /v1/models response under each model's `pricing` block (per-token
    # rates as strings).
    "gmi": Provider(
        slug="gmi",
        name="GMI Cloud",
        supports_prepaid=True,
        provider_policy=(
            "GMI runs isolated/VPC GPU inference, but that is network isolation, "
            "NOT an attested TEE — so no confidential-compute, zero-retention, or "
            "E2EE claim is marked. Retention/training terms are unverified (the "
            "published policy page is JavaScript-only and would not render)."
        ),
        provider_policy_url="https://gmicloud.ai/legal/privacy",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # FriendliAI — OpenAI-compatible serverless Model API at
    # api.friendli.ai/serverless/v1. Hosts GLM 5.2 plus a compact
    # high-value open-model catalog. Pricing + upstream IDs are read
    # directly from /models by scripts/pricing/providers/friendli.py.
    "friendli": Provider(
        slug="friendli",
        name="FriendliAI",
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "FriendliAI states that its serverless Model API does not retain or log "
            "prompts or responses after processing and does not use them for training. "
            "TrustedRouter does not route through Dedicated Endpoints, where customers "
            "can opt into content logging."
        ),
        provider_policy_url="https://learn.friendli.ai/articles/7463982206-zero-data-retention",
        # FriendliAI's own terms name FriendliAI Corp. with a San Francisco, CA
        # address, apply the laws of the State of California, and place
        # non-arbitrated disputes in San Francisco County courts.
        # https://friendli.ai/terms
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Baseten — OpenAI-compatible Model APIs at inference.baseten.co/v1.
    # Public catalog + pricing is exposed from /v1/models; prompt/output
    # prices are dollars per token and are converted to integer microdollars
    # by scripts/pricing/providers/baseten.py.
    "baseten": Provider(
        slug="baseten",
        name="Baseten",
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Baseten states that it does not store synchronous Model API inputs "
            "or outputs by default. TrustedRouter uses the synchronous Model API "
            "path; Baseten documents separate temporary input storage for async "
            "inference."
        ),
        provider_policy_url="https://docs.baseten.co/observability/security",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Telnyx Inference — OpenAI-compatible chat completions at
    # api.telnyx.com/v2/ai/openai. Hourly refresh uses authenticated model
    # prices, with standard-tier product API prices for missing rates.
    "telnyx": Provider(
        slug="telnyx",
        name="Telnyx",
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Telnyx's published policy states zero data retention for Telnyx-hosted "
            "/v2/ai/openai/chat/completions and /v2/ai/openai/embeddings: content is "
            "processed in memory and discarded after the response; request metadata is retained. "
            "TrustedRouter currently publishes hosted chat routes and adapts Responses "
            "to chat completions. Stateful Responses, AI Assistants with conversation "
            "history, third-party models and /v2/ai/embeddings are outside this ZDR scope. "
            "OpenAI-compatible embeddings may run in any region. DPA 3.1 restricts training "
            "of models available to others, with exceptions for written opt-in or "
            "data de-identified under 3.5. "
            "This is policy-backed ZDR, not confidential compute or verified end-to-end attestation."
        ),
        provider_policy_url="https://telnyx.com/privacy-policy",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Wafer — OpenAI-compatible serverless API at pass.wafer.ai/v1. Wafer says
    # every serverless request is ZDR by default. The claim still comes from
    # each model's own zdr_supported flag (catalog_privacy.py), so a model that
    # loses the flag loses the label; Wafer had such models before.
    "wafer": Provider(
        slug="wafer",
        name="Wafer",
        supports_prepaid=True,
        provider_policy=(
            "Wafer states that every serverless request has zero data retention "
            "by default: it does not save prompts or outputs, may keep recent "
            "prompts in server memory for caching, and keeps request metadata. "
            "TrustedRouter labels a model ZDR only if Wafer's model list last "
            "reported it as ZDR."
        ),
        provider_policy_url="https://docs.wafer.ai/serverless/zero-data-retention",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Crusoe Managed Inference — OpenAI-compatible API at
    # api.inference.crusoecloud.com/v1. Publishes model availability,
    # supported parameters, context, and pricing in /v1/models; TR keeps
    # provider-native upstream IDs in data/provider_models/crusoe.json.
    "crusoe": Provider(
        slug="crusoe",
        name="Crusoe",
        supports_prepaid=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. Crusoe's Managed Inference "
            "docs and pricing/catalog pages are linked for model and API "
            "data-handling review."
        ),
        provider_policy_url="https://docs.crusoecloud.com/managed-inference/overview/",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Makora Inference — OpenAI-compatible API at inference.makora.com/v1.
    # Its authenticated /v1/models feed supplies model IDs, context windows,
    # capabilities, and account-billable prices to the generated manifest.
    "makora": Provider(
        slug="makora",
        name="Makora",
        supports_prepaid=True,
        provider_policy=(
            "Makora's Developer Pro and pay-as-you-go tiers advertise ZDR, but "
            "permit encrypted on-host SSD caches with no fixed deletion deadline "
            "and retention of flagged content for safety investigations. Starter "
            "and Developer tiers retain content for 30 days. No training on any "
            "tier. These routes remain excluded from strict ZDR."
        ),
        provider_policy_url="https://www.makora.com/privacy-policy",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "chutes": Provider(
        slug="chutes",
        name="Chutes",
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_confidential_compute=True,
        provider_e2ee=True,
        provider_policy=(
            "TrustedRouter encrypts each request to an attested Chutes workload "
            "and verifies Intel TDX plus NVIDIA GPU attestation inside the "
            "TrustedRouter enclave before sending content. Verification fails "
            "closed. Chutes also documents no prompt/output storage or training."
        ),
        provider_policy_url="https://chutes.ai/docs/core-concepts/security-architecture",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "digitalocean": Provider(
        slug="digitalocean",
        name="DigitalOcean Gradient AI",
        supports_prepaid=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. DigitalOcean's Gradient AI "
            "model and pricing documentation is linked for data-handling review."
        ),
        provider_policy_url="https://docs.digitalocean.com/products/inference/",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "cloudflare-workers-ai": Provider(
        slug="cloudflare-workers-ai",
        name="Cloudflare Workers AI",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Marked ZDR via TrustedRouter's arrangement: TrustedRouter has "
            "enabled the zero-data-retention setting on the Cloudflare account "
            "these routes use. Cloudflare documents that Workers AI retains no "
            "inputs or outputs after ordinary stateless inference and does not "
            "train on customer content; TrustedRouter uses no stateful features "
            "and sends AI Gateway's no-log, no-payload-log and skip-cache "
            "headers on every request. Only Workers AI-hosted models route here; "
            "third-party passthrough stays disabled. Cloudflare's documented "
            "legal, safety and security exceptions still apply. Prepaid only "
            "(no BYOK), so every request uses TrustedRouter's account."
        ),
        provider_policy_url="https://developers.cloudflare.com/workers-ai/platform/data-usage/",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "inceptron": Provider(
        slug="inceptron",
        name="Inceptron",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Inceptron documents zero retention by default: API prompts and "
            "outputs are processed transiently and discarded after processing."
        ),
        provider_policy_url="https://www.inceptron.io/privacy",
        provider_headquarters_country=PROVIDER_JURISDICTION_SE,
    ),
    "morph": Provider(
        slug="morph",
        name="Morph",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "Morph's public paid tier documents up to 30 days of content "
            "retention. Zero retention is reserved for enterprise contracts."
        ),
        provider_policy_url="https://www.morphllm.com/privacy",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "atlas-cloud": Provider(
        slug="atlas-cloud",
        name="Atlas Cloud",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "Atlas Cloud publishes a platform zero-retention policy, while its "
            "aggregated model routes can involve downstream providers. "
            "TrustedRouter keeps the public route tier conservative pending "
            "downstream-path contractual verification."
        ),
        provider_policy_url="https://www.atlascloud.ai/zero-data-retention",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "streamlake": Provider(
        slug="streamlake",
        name="StreamLake",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No provider-ZDR claim is tracked. StreamLake's public privacy "
            "policy is linked for API data-handling review."
        ),
        provider_policy_url=("https://www.streamlake.ai/document/DOC/mgkci47q13qr66h9i54"),
        provider_headquarters_country=PROVIDER_JURISDICTION_SG,
    ),
    "neurometric": Provider(
        slug="neurometric",
        name="Neurometric AI",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Neurometric states that TrustedRouter requests run with upstream "
            "trace logging disabled: prompts and completions are not written "
            "to observability or object storage, and only aggregate request "
            "counts and token totals are retained. This is classified as "
            "no-store, not contractual ZDR or confidential compute."
        ),
        provider_policy_url="https://www.neurometric.ai/privacy",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "engy": Provider(
        slug="engy",
        name="Engy",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=True,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Engy's October 21 policy distinguishes its no-content-logging "
            "gateway from independent GPU workers. End-to-end ZDR requires "
            "provider.zdr=true or a verified account/key setting; TrustedRouter "
            "has not verified that setting for this route. Requests without it "
            "may reach independently operated workers. Integrity audits may "
            "retain output token IDs on qwen3.6-35b-a3b for 30 days. These routes "
            "are not strict ZDR, confidential inference or verified E2EE."
        ),
        provider_policy_url="https://engy.ai/privacy",
        # No country recorded: see PROVIDER_JURISDICTION_UNVERIFIED["engy"].
    ),
    "pearl": Provider(
        slug="pearl",
        name="Pearl Research Labs",
        supports_prepaid=True,
        supports_byok=False,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Pearl Research states that it retains operational metadata for "
            "security and does not train on customer data. No public "
            "contractual zero-data-retention terms are linked, so "
            "TrustedRouter classifies these routes as Open and excludes "
            "them from ZDR, confidential-compute, and E2EE routing."
        ),
        provider_policy_url="https://pearlresearch.ai/legal/privacy",
        provider_headquarters_country=PROVIDER_JURISDICTION_IL,
    ),
    "stepfun": Provider(
        slug="stepfun",
        name="StepFun",
        supports_prepaid=True,
        supports_byok=False,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "StepFun's public privacy policy does not provide contractual "
            "zero retention or confidential-compute guarantees for API "
            "requests. TrustedRouter therefore classifies this route as "
            "Open."
        ),
        provider_policy_url="https://platform.stepfun.com/legal/privacy-policy.html",
        provider_headquarters_country=PROVIDER_JURISDICTION_CN,
    ),
    "relace": Provider(
        slug="relace",
        name="Relace",
        supports_prepaid=True,
        supports_byok=False,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Relace's public API documentation does not publish contractual "
            "zero retention, confidential compute, or end-to-end encryption "
            "for hosted open-model requests. This route is Open."
        ),
        provider_policy_url="https://docs.relace.ai/api-reference/introduction",
    ),
    "recraft": Provider(
        slug="recraft",
        name="Recraft",
        supports_chat=False,
        supports_prepaid=True,
        supports_byok=False,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Recraft's developer terms say API inputs and outputs are not "
            "used to train its models, but do not promise zero retention or "
            "confidential compute. This route is Open."
        ),
        provider_policy_url="https://www.recraft.ai/legal/terms",
    ),
    "bfl": Provider(
        slug="bfl",
        name="Black Forest Labs",
        supports_chat=False,
        supports_prepaid=True,
        supports_byok=False,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Black Forest Labs does not publish contractual zero retention, "
            "confidential compute, or end-to-end encryption for the hosted "
            "FLUX API. This route is Open."
        ),
        provider_policy_url="https://bfl.ai/legal/developer-terms-of-service",
        # Black Forest Labs GmbH identifies Freiburg, Germany as its legal
        # address. https://bfl.ai/imprint
        provider_headquarters_country=PROVIDER_JURISDICTION_DE,
    ),
    "decart": Provider(
        slug="decart",
        name="Decart",
        supports_chat=False,
        supports_prepaid=True,
        supports_byok=False,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Decart's public terms permit service-related use of submitted "
            "content and do not promise zero retention or confidential "
            "compute. This route is Open."
        ),
        provider_policy_url="https://decart.ai/terms",
        # Decart.AI, Inc. publishes a Wilmington, Delaware address in its
        # terms. https://decart.ai/terms
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "nvidia-nim": Provider(
        slug="nvidia-nim",
        name="NVIDIA NIM",
        supports_chat=True,
        supports_prepaid=True,
        supports_byok=False,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "NVIDIA's hosted NIM API Catalog endpoints are preview services for "
            "development and prototyping. TrustedRouter exposes chat-capable models "
            "from its configured API Catalog key as Open routes. NVIDIA requires "
            "an NVIDIA AI Enterprise entitlement for production deployments. NVIDIA "
            "does not publish hosted preview token rates, so TrustedRouter uses a "
            "conservative fallback price and excludes these routes from price indexing."
        ),
        provider_policy_url="https://docs.api.nvidia.com/nim/docs/run-anywhere",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "wandb": Provider(
        slug="wandb",
        name="CoreWeave",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=True,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "CoreWeave Serverless Inference uses the Weights & Biases (W&B) API. "
            "These routes use the Open privacy tier. TrustedRouter has not verified "
            "zero retention, confidential compute or end-to-end encryption for this "
            "service and does not enable Weave tracing."
        ),
        provider_policy_url="https://docs.coreweave.com/products/inference/serverless",
        # Weights and Biases, LLC is the US entity identified by W&B's terms.
        # https://wandb.ai/site/terms/
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "confidential-ai": Provider(
        slug="confidential-ai",
        name="Confidential AI",
        supports_chat=True,
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_confidential_compute=True,
        provider_e2ee=False,
        provider_policy=(
            "Confidential AI (Inexorable, Inc.) publishes zero prompt/completion "
            "retention and no training on customer data. Operational and billing "
            "metadata are retained. Inference is served in the US and El Salvador. "
            "Only the managed DeepSeek V4.1 Flash 1017 text endpoint qualifies for "
            "Confidential routing with verified, attestation-bound TLS. "
            "This is not a provider-wide guarantee."
        ),
        provider_policy_url="https://confidential.ai/legal/privacy-policy",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "scaledown": Provider(
        slug="scaledown",
        name="ScaleDown",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Carbon ScaleDown, Inc. serves compression, summarization, extraction, "
            "and classification tasks. Its public DPA commits to volatile-memory "
            "processing, zero retention of customer inputs and outputs, no model "
            "training on customer data, and US-only processing. Content-free "
            "operational logs may be retained for up to 90 days. These are ZDR "
            "routes, not attested confidential-compute or E2EE routes. Input "
            "tokens are billable; output tokens are free."
        ),
        provider_policy_url="https://scaledown.ai/dpa",
        # Carbon ScaleDown, Inc., Delaware corporation; provider onboarding
        # attestation and the public DPA identify the US operating entity.
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "nscale": Provider(
        slug="nscale",
        name="Nscale",
        supports_chat=True,
        supports_embeddings=True,
        supports_prepaid=True,
        supports_byok=False,
        stores_content=True,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Nscale publishes a general nonlogging statement for serverless "
            "inference, but TrustedRouter has not verified a contractual "
            "zero-retention commitment for this account. These routes remain "
            "Open and make no confidential-compute or E2EE claim."
        ),
        provider_policy_url="https://docs.nscale.com/changelog/changelog",
        provider_headquarters_country=PROVIDER_JURISDICTION_GB,
    ),
    "databricks": Provider(
        slug="databricks",
        name="Databricks",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=True,
        provider_zero_data_retention=False,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Databricks Foundation Model APIs are a Designated Service and "
            "pay-per-token workloads are HIPAA compliant. Databricks may "
            "temporarily process or store inputs and outputs for abuse "
            "prevention, and may process data outside the originating cloud "
            "or region. This route is therefore Open privacy, not ZDR, "
            "confidential compute, or end-to-end encrypted."
        ),
        provider_policy_url=(
            "https://docs.databricks.com/aws/en/machine-learning/foundation-model-apis/compliance"
        ),
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "zero-g": Provider(
        slug="zero-g",
        name="0G Private Computer",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=None,
        provider_confidential_compute=True,
        provider_e2ee=False,
        provider_policy=(
            "0G labels these routes private, TeeML, TEE-attested, and healthy. "
            "TrustedRouter requests that mode with X-0G-Provider-Trust-Mode: "
            "private and excludes standard and TeeTLS routes. The current live "
            "0G router path does not expose the route quote, audited code "
            "measurement, or response authentication needed for TrustedRouter "
            "to verify and encrypt each request end to end, so 0G is not in the "
            "trustedrouter/e2e pool."
        ),
        provider_policy_url="https://pc.0g.ai/models",
        # Zero Gravity Labs, Inc., a Delaware corporation, is named as data
        # controller in the privacy policy for the 0g.ai domain that hosts the
        # routed endpoint (router-api.0g.ai), and that policy applies Delaware
        # law. https://0g.ai/privacy-policy
        # Jurisdiction nuance: the separate 0G Foundation is a Cayman Islands
        # foundation company whose own policy covers 0gfoundation.ai, not this
        # endpoint. https://www.0gfoundation.ai/privacy-policy
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # DeepInfra — large open-weight catalog (Llama, Gemma 4, Qwen,
    # DeepSeek, etc.). OpenAI-compatible at api.deepinfra.com/v1/openai.
    # Pricing in the /v1/openai/models response under
    # metadata.pricing.{input_tokens,output_tokens} as USD per million.
    "deepinfra": Provider(
        slug="deepinfra",
        name="DeepInfra",
        supports_embeddings=True,
        supports_rerank=True,
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=False,
        provider_policy=(
            "Tracked as no-store, not strict ZDR. DeepInfra documents memory-only "
            "handling and no training for ordinary inference, but reserves the "
            "right to log a small portion of requests for debugging or security. "
            "Google- and Anthropic-backed routes also inherit those vendors' terms."
        ),
        provider_policy_url="https://docs.deepinfra.com/account/data-privacy",
        # DEEP INFRA, INC., a Delaware corporation at 2625 Middlefield Road
        # #460, Palo Alto, CA 94306, per its own terms, which apply Delaware law.
        # https://deepinfra.com/terms
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Nebius Token Factory — OpenAI-compatible shared inference for
    # open-weight models. The /v1/models feed publishes exact upstream
    # model IDs with mixed-case authors, so TR carries a provider-native
    # supplement and passes upstream_id through unchanged.
    "nebius": Provider(
        slug="nebius",
        name="Nebius Token Factory",
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Marked ZDR via TrustedRouter's arrangement — Nebius RETAINS inputs/"
            "outputs by default (for speculative decoding); zero retention is an "
            "opt-in control, which the deployed Nebius account has enabled. Nebius "
            "does not train on customer data. In a rollout from 2026-11-27 to "
            "2026-12-01, Nebius adds an invisible statistical watermark to text "
            "from all its text-generation endpoints (EU AI Act marking); Nebius "
            "says request and response formats are unchanged but output variety "
            "and generation speed may be reduced."
        ),
        # Output watermarking is disclosed in the policy text only. It changes
        # what the model emits, not what Nebius retains, so it does not move
        # stores_content / ZDR or the privacy tier. Source: Nebius Token
        # Factory product notice dated 2026-11-26.
        provider_policy_url="https://docs.studio.nebius.com/legal/legal-quick-guide",
        # Nebius's own legal guide for Token Factory, the service whose
        # api.tokenfactory.nebius.com endpoint is routed to here, says the
        # service is supplied by Nebius B.V., a company incorporated in the
        # Netherlands and a subsidiary of Nebius Group N.V. (NASDAQ: NBIS).
        # https://docs.tokenfactory.nebius.com/legal/legal-quick-guide
        provider_headquarters_country=PROVIDER_JURISDICTION_NL,
    ),
    # MiniMax first-party API. OpenAI-compatible at api.minimax.io/v1;
    # public TR IDs use the OpenRouter-style minimax/<slug> form while
    # endpoint.upstream_id preserves MiniMax's exact mixed-case ID.
    "minimax": Provider(
        slug="minimax",
        name="MiniMax",
        supports_prepaid=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. MiniMax's product privacy overview "
            "is linked for users who need to review API/open-platform terms."
        ),
        provider_policy_url="https://www.minimax.io/privacy-policy-v2.html",
        # MiniMax Group Inc. (稀宇科技) is based in Shanghai, China and listed in
        # Hong Kong (SEHK: 100). https://en.wikipedia.org/wiki/MiniMax_Group
        # Nanonoble Pte. Ltd., 152 Beach Road, #14-02 Gateway East, Singapore
        # 189721 -- the Service Provider named by the MiniMax Open Platform
        # terms governing the routed endpoint api.minimax.io, under Singapore
        # law with SIAC arbitration. Verified 2026-08-17. An earlier revision
        # recorded CN and claimed the reachable legal pages named no non-China
        # operator; they do -- the terms render only under JavaScript, so a
        # plain fetch missed them. Same fact pattern as Z.AI, recorded the same
        # way. The lab is Chinese and is recorded as such in the origin map.
        # https://platform.minimax.io/protocol/terms-of-service
        provider_headquarters_country=PROVIDER_JURISDICTION_SG,
    ),
    # Thinking Machines Lab Tinker sampler. The 256K Inkling endpoint is
    # provider-native and OpenAI-compatible. Keep its privacy posture
    # conservative until account-specific retention terms are documented.
    "thinkingmachines": Provider(
        slug="thinkingmachines",
        name="Thinking Machines Lab",
        supports_prepaid=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. Thinking Machines Lab's "
            "model and pricing documentation is linked for model capability "
            "and API review."
        ),
        provider_policy_url="https://tinker-docs.thinkingmachines.ai/tinker/models/",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    # Xiaomi MiMo — OpenAI-compatible chat (api.xiaomimimo.com/v1). MiMo-V2 /
    # V2.5 agent models. Models + prices are in data/provider_models/xiaomi.json.
    "xiaomi": Provider(
        slug="xiaomi",
        name="Xiaomi MiMo",
        supports_prepaid=True,
        provider_policy=(
            "No provider-ZDR claim is tracked here. Xiaomi MiMo's open-platform "
            "terms are linked for users who need to review API data handling."
        ),
        provider_policy_url="https://platform.xiaomimimo.com/",
        # Xiaomi Corporation's 2025 annual report gives its head office and
        # principal place of business as Xiaomi Campus, Anningzhuang Road,
        # Haidian District, Beijing, PRC, with a registered office in the Cayman
        # Islands and a Hong Kong place of business; it is listed on HKEX (1810).
        # https://ir.mi.com/system/files-encrypted/nasdaq_kms/assets/2026/04/28/5-29-08/Xiaomi%202025%20AR_EN.pdf
        # Jurisdiction nuance: the MiMo platform terms and privacy pages under
        # mimo.mi.com render only under JavaScript and name Xiaomi without a
        # contracting entity, so the group's operating home is what is recorded.
        provider_headquarters_country=PROVIDER_JURISDICTION_CN,
    ),
    # Alibaba Cloud Model Studio / DashScope — workspace-scoped OpenAI-compatible
    # endpoint. The configured key is for an EU Central / Frankfurt MAAS
    # workspace, so provider-native model availability comes from that
    # workspace's /compatible-mode/v1/models response.
    "alibaba": Provider(
        slug="alibaba",
        name="Alibaba Cloud Model Studio",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No provider-ZDR claim is tracked here. Alibaba Cloud Model Studio "
            "model availability and pricing are linked for users who need to "
            "review API data handling and regional deployment scope."
        ),
        provider_policy_url="https://www.alibabacloud.com/help/en/model-studio/model-pricing",
        # Alibaba Group Holding Limited gives its principal executive offices as
        # 969 West Wen Yi Road, Yuhang District, Hangzhou, China.
        # https://www.alibabagroup.com/en-US/faqs-corporate-information
        # Jurisdiction nuance: Alibaba Cloud's membership agreement picks the
        # contracting entity from the customer's billing address — Alibaba Cloud
        # (Singapore) Private Limited, Alibaba (Netherlands) B.V. for the EEA,
        # Alibaba Cloud US LLC, and others — so the entity billing TrustedRouter
        # may not be the Chinese parent, and the configured workspace runs in the
        # eu-central-1 Frankfurt region. The membership agreement alone cannot
        # settle it -- it selects the contracting entity by billing address and
        # names only non-China entities -- so this is recorded from
        # TrustedRouter's own account relationship with the provider (operator
        # knowledge, 2026-08-17), which is the invoice-level fact the agreement
        # points at. The lab (Qwen) is Chinese and is recorded separately in the
        # origin map.
        # https://www.alibabacloud.com/help/en/legal/latest/alibaba-cloud-international-website-membership-agreement
        provider_headquarters_country=PROVIDER_JURISDICTION_CN,
    ),
    # Microsoft Foundry direct deployments in eastus2. Availability and exact
    # regional list prices are synchronized from Azure's account-scoped model,
    # quota, deployment, and Retail Prices APIs. The approved managed Foundry
    # account is scoped further by the exact-route review in managed_retention;
    # partner-hosted services and future models never inherit this approval.
    "azure": Provider(
        slug="azure",
        name="Microsoft Azure AI Foundry",
        supports_messages=True,
        supports_prepaid=True,
        supports_byok=True,
        provider_zero_data_retention=False,
        prepaid_zero_data_retention=True,
        prepaid_zero_data_retention_effective_on="2026-11-12",
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "ZDR is approved for reviewed TR-funded Azure-hosted Foundry routes. Microsoft "
            "approved modified abuse monitoring on November 12, 2026, and "
            "ContentLogging=false was verified on TrustedRouter's serving resource. "
            "Partner-hosted services, Azure Speech previews, unreviewed models and "
            "customer BYOK credentials are not covered. This is policy-backed ZDR, not upstream confidential "
            "compute or E2EE."
        ),
        provider_policy_url=(
            "https://learn.microsoft.com/en-us/azure/foundry/responsible-ai/openai/data-privacy"
        ),
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "ltx": Provider(
        slug="ltx",
        name="Lightricks LTX",
        supports_chat=False,
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No provider-ZDR, confidential-compute, or E2EE claim is tracked for "
            "the LTX video API. TrustedRouter relays and does not durably store "
            "prompt or generated video content."
        ),
        provider_policy_url="https://ltx.io/terms-of-use",
        # Lightricks Ltd., Yesha'yahu Leibowitz 30, Jerusalem, Israel, is the
        # named data controller in the LTX Platform privacy policy, whose data
        # protection officer answers at dpo@ltx.io — the ltx.io service routed to
        # here. https://static.lightricks.com/legal/Privacy%20Policy%20-%20LTX%20Platform.pdf
        # Jurisdiction nuance: the LTX Studio terms contract through Lightricks
        # US Inc. (Chicago, IL) when the customer is incorporated in a US state,
        # so the billing counterparty can be American while the operator and
        # controller stay Israeli.
        # https://static.lightricks.com/legal/LTXS-Terms%20of%20Service%20Online.pdf
        provider_headquarters_country=PROVIDER_JURISDICTION_IL,
    ),
    "runway": Provider(
        slug="runway",
        name="Runway",
        supports_chat=False,
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No provider-ZDR, confidential-compute, or E2EE claim is tracked for "
            "the Runway video API. TrustedRouter relays and does not durably store "
            "prompt or generated video content."
        ),
        provider_policy_url="https://runwayml.com/privacy-policy",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "kling": Provider(
        slug="kling",
        name="Kling AI",
        supports_chat=False,
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No provider-ZDR, confidential-compute, or E2EE claim is tracked for "
            "the Kling video API. TrustedRouter relays and does not durably store "
            "prompt or generated video content."
        ),
        provider_policy_url="https://kling.ai/privacy-policy",
        # China. Kling AI is Kuaishou Technology's product (Kuaishou head
        # office: Haidian District, Beijing). Its policy pages answer HTTP 446
        # to our fetches, so this is recorded from TrustedRouter's own account
        # relationship with the provider (operator knowledge, 2026-08-17)
        # rather than from a published document.
        provider_headquarters_country=PROVIDER_JURISDICTION_CN,
    ),
    "upstage": Provider(
        slug="upstage",
        name="Upstage",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No contractual zero-retention, confidential-compute, or E2EE claim "
            "is tracked for TrustedRouter's Upstage account. This route is Open."
        ),
        provider_policy_url="https://console.upstage.ai/docs/getting-started/models",
        provider_headquarters_country=PROVIDER_JURISDICTION_KR,
    ),
    "sail-research": Provider(
        slug="sail-research",
        name="Sail Research",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Sail's public DPA and security documentation provide default ZDR "
            "for inference: Sail and its subprocessors process prompts and "
            "outputs ephemerally in memory, without persistent storage or "
            "training absent written consent. Files API uploads and stateful "
            "Sailboxes are excluded. This is policy-backed ZDR, not verified "
            "confidential compute or E2EE."
        ),
        provider_policy_url="https://docs.sailresearch.com/security",
    ),
    "perplexity": Provider(
        slug="perplexity",
        name="Perplexity",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No contractual zero-retention, confidential-compute, or E2EE claim "
            "is tracked for TrustedRouter's Perplexity account. Sonar is held: "
            "Perplexity now charges Agent API tool calls per invocation, not the "
            "fixed per-request fee our Sonar integration supports."
        ),
        provider_policy_url="https://docs.perplexity.ai/",
    ),
    "reka": Provider(
        slug="reka",
        name="Reka AI",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No contractual zero-retention, confidential-compute, or E2EE claim "
            "is tracked for TrustedRouter's Reka account. This route is Open."
        ),
        provider_policy_url="https://docs.reka.ai/",
    ),
    "nextbit": Provider(
        slug="nextbit",
        name="NextBit",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "NextBit's global API can use third-party infrastructure outside the EEA. "
            "Its DPA permits exceptional legal retention for up to 30 days, so this "
            "route remains Open. Use NextBit (EU) for Spain-only processing and "
            "zero content retention. No confidential-compute or E2EE claim is made."
        ),
        provider_policy_url="https://www.nextbit256.com/docs/dpa",
        provider_headquarters_country="ES",
    ),
    "nextbit-eu": Provider(
        slug="nextbit-eu",
        name="NextBit (EU)",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "NextBit's EU API processes inference exclusively in Spain. Its public DPA "
            "sections 4 and 11 prohibit retaining prompts, outputs, or content logs and "
            "using them for training; operational metadata is retained. This route uses "
            "eu.api.nextbit256.com, never the global API. Special-category personal data "
            "requires a separate agreement under section 13. No confidential-compute "
            "or E2EE claim is made."
        ),
        provider_policy_url="https://www.nextbit256.com/docs/dpa",
        provider_headquarters_country="ES",
    ),
    "akashml": Provider(
        slug="akashml",
        name="AkashML",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No contractual zero-retention, confidential-compute, or E2EE claim "
            "is tracked for TrustedRouter's AkashML account. This route is Open."
        ),
        provider_policy_url="https://akashml.com/",
    ),
    "abliteration": Provider(
        slug="abliteration", name="Abliteration", supports_prepaid=True, supports_byok=False,
        stores_content=False, provider_zero_data_retention=True,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy=(
            "Core chat inference does not retain or train on prompts, completions or images. "
            "Operational and billing metadata are retained for the account lifetime and legal requirements. "
            "Optional web search/fetch are not ZDR and are not enabled by this integration. "
            "US inference is the default; EU residency requires a separate arrangement. "
            "No confidential-compute or renewable-energy claim has been verified."
        ),
        provider_policy_url="https://abliteration.ai/data-handling",
    ),
    "abliterate": Provider(
        slug="abliterate",
        name="Abliterate",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "Abliterate says prompts and completions are discarded after each request, "
            "but they transit an upstream inference provider whose retention is not "
            "identified in its terms. End-to-end ZDR and confidential inference are "
            "unverified."
        ),
        provider_policy_url="https://abliterate.ai/terms",
    ),
    "mancer": Provider(
        slug="mancer",
        name="Mancer",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No contractual zero-retention, confidential-compute, or E2EE claim "
            "is tracked for TrustedRouter's Mancer account. This route is Open."
        ),
        provider_policy_url="https://mancer.tech/docs-api/",
    ),
    "aion-labs": Provider(
        slug="aion-labs",
        name="Aion Labs",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No contractual zero-retention, confidential-compute, or E2EE claim "
            "is tracked for TrustedRouter's Aion Labs account. This route is Open."
        ),
        provider_policy_url="https://aionlabs.ai/",
    ),
    "sambanova": Provider(
        slug="sambanova",
        name="SambaNova",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No contractual zero-retention, confidential-compute, or E2EE claim "
            "is tracked for TrustedRouter's SambaNova account. This route is Open."
        ),
        provider_policy_url="https://docs.sambanova.ai/",
    ),
    "arcee": Provider(
        slug="arcee",
        name="Arcee AI",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "Arcee's July 24 privacy policy permits collection of inputs and "
            "outputs to provide and improve its services. No route-specific "
            "ZDR exception is verified for TrustedRouter's account. These "
            "routes remain Open, not confidential compute or E2EE."
        ),
        provider_policy_url="https://www.arcee.ai/privacy-policy",
    ),
    "perceptron-inc": Provider(
        slug="perceptron-inc",
        name="Perceptron Inc",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy="Open. No contractual ZDR or attested inference is verified for this account.",
        provider_policy_url="https://docs.perceptron.inc/perceptron-mk1.5/best-practices/security",
    ),
    "perceptron": Provider(
        slug="perceptron",
        name="Perceptron Cloud (perceptron.cloud)",
        supports_prepaid=False,
        supports_byok=False,
        provider_policy=(
            "This is the perceptron.cloud catalog, not the Perceptron Inc platform "
            "that serves Mk1.5. No prepaid or BYOK route is enabled here. "
            "No contractual zero retention, confidential compute or E2EE is verified."
        ),
        provider_policy_url="https://perceptron.cloud/docs/inference",
    ),
    "inception": Provider(
        slug="inception",
        name="Inception Labs",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No contractual zero-retention, confidential-compute, or E2EE claim "
            "is tracked for TrustedRouter's Inception account. This route is Open."
        ),
        provider_policy_url="https://docs.inceptionlabs.ai/",
    ),
    "sakana": Provider(
        slug="sakana",
        name="Sakana AI",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "No contractual zero-retention, confidential-compute, or E2EE claim "
            "is tracked for TrustedRouter's Sakana account. Version-pinned routes "
            "use Sakana's first-party token prices and authenticated availability."
        ),
        provider_policy_url="https://console.sakana.ai/privacy-policy",
    ),
    # These providers are recorded so their public provider pages and compliance
    # posture are explicit, but they are not admitted to the chat gateway. Their
    # credentials either address an asynchronous media/deployment API or their
    # account does not expose exact billable token prices yet.
    "google-cloud-speech": Provider(
        slug="google-cloud-speech", name="Google Cloud Speech-to-Text", supports_chat=False,
        supports_prepaid=True, supports_byok=False, provider_headquarters_country=PROVIDER_JURISDICTION_US,
        provider_policy="Synchronous Speech-to-Text V2 in the US. No provider-side ZDR or attestation claim.",
        provider_policy_url="https://cloud.google.com/speech-to-text/docs/data-logging",
    ),
    "fish-audio": Provider(
        slug="fish-audio", name="Fish Audio", supports_chat=False, supports_prepaid=True, supports_byok=False,
        provider_policy="Native transcription and speech synthesis. Audio-specific retention commitments have not been verified.",
        provider_policy_url="https://fish.audio/privacy/",
    ),
    "elevenlabs": Provider(
        slug="elevenlabs", name="ElevenLabs", supports_chat=False,
        supports_prepaid=True, supports_byok=False,
        # Eleven Labs Inc.; https://elevenlabs.io/contact-legal
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
        provider_policy=(
            "Native text-to-speech with character-based billing. Standard retention "
            "applies; enterprise Zero Retention Mode is not enabled on this route. "
            "No confidential-compute or provider-side E2EE claim is made."
        ),
        provider_policy_url="https://elevenlabs.io/docs/overview/administration/zero-retention-mode",
    ),
    "krea": Provider(
        slug="krea",
        name="Krea",
        supports_chat=False,
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "Krea exposes an asynchronous media API, not a shared OpenAI-compatible "
            "chat catalog. TrustedRouter supports Krea 2 Medium with exact fixed "
            "per-image billing. The route remains dark until its paid generation "
            "canary succeeds; Krea requires a funded API balance, separate from "
            "its workspace credits. No ZDR or confidential-compute claim is tracked."
        ),
        provider_policy_url="https://docs.krea.ai/",
    ),
    "modal": Provider(
        slug="modal",
        name="Modal",
        supports_chat=False,
        supports_prepaid=False,
        supports_byok=False,
        provider_policy=(
            "The configured Modal credentials deploy workloads; they do not identify "
            "a shared model catalog. Modal remains non-routable until explicit "
            "deployment endpoints and prices are configured."
        ),
        provider_policy_url="https://modal.com/docs",
    ),
    "byteplus": Provider(
        slug="byteplus",
        name="BytePlus ModelArk",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "Direct BytePlus ModelArk inference. Availability and standard token "
            "prices are refreshed from BytePlus's native catalog and pricing "
            "documentation. Video availability requires a verified native adapter."
        ),
        provider_policy_url="https://docs.byteplus.com/en/docs/ModelArk",
    ),
    "riverflow": Provider(
        slug="riverflow",
        name="Riverflow",
        supports_chat=False,
        supports_prepaid=False,
        supports_byok=False,
        provider_policy=(
            "Riverflow is a variable-credit media workflow API, not a shared "
            "token-priced chat endpoint. Its configured credential is rejected by "
            "the live MCP endpoint, and no exact per-job billable receipt is exposed. "
            "It remains fail-closed until both contracts are available."
        ),
        provider_policy_url=("https://www.riverflow.ai/research/introducing-sourceful-riverflow-1"),
    ),
    "io-net": Provider(
        slug="io-net",
        name="IO Intelligence",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "In its September 28, 2026 marketplace submission, io.net states that "
            "inference prompts and completions are processed only in memory, are "
            "not stored or logged, and are not used for training. Content-free "
            "operational metadata is retained for billing, capacity planning and "
            "abuse prevention. This is a provider declaration: the reviewed public "
            "privacy policy does not establish inference-specific zero-retention "
            "terms, and the applicable DPA has not been reviewed. Routes remain "
            "Open pending that evidence. Confidential compute is offered on "
            "request, but this integration has no verified confidential-compute "
            "or provider-side E2EE guarantee."
        ),
        provider_policy_url="https://io.net/privacy",
        # IO.NET Inc., Delaware corporation: public privacy policy section 1.
        # Operator jurisdiction is not US-only inference; Canada is also declared.
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "boundless": Provider(
        slug="boundless", name="Boundless", supports_prepaid=True, supports_byok=False,
        provider_headquarters_country="US",
        provider_policy=(
            "Boundless's October 27 terms prohibit persistent input/output storage "
            "after real-time processing, while retaining content-free request "
            "records for up to 90 days. The terms still disclaim third-party "
            "infrastructure practices; an equivalent downstream retention "
            "commitment is not verified. Routes remain outside strict ZDR, "
            "confidential compute and E2EE."
        ),
        provider_policy_url="https://inference.boundless.network/terms",
    ),
    "zro": Provider(
        slug="zro", name="Zro (MoonMath)", supports_prepaid=True, supports_byok=False,
        stores_content=False, provider_zero_data_retention=True,
        provider_policy=(
            "Zro declares no retention of prompts, outputs or request bodies and no "
            "training or secondary use without separate consent, including by its "
            "infrastructure providers. Short-lived, account-scoped prompt caches and "
            "content-free operational metadata remain. This is provider-declared ZDR, "
            "not independently verified confidential compute or E2EE."
        ),
        provider_policy_url="https://zro.moonmath.ai/docs/privacy",
    ),
    "hyperbolic": Provider(
        slug="hyperbolic", name="Hyperbolic", supports_chat=False,
        supports_prepaid=False, supports_byok=False,
        provider_policy=(
            "The configured key was rejected by the documented current and legacy "
            "inference catalog hosts with HTTP 401. Inference routes remain disabled "
            "pending valid credentials, current per-token prices and successful canaries. "
            "No ZDR or confidential-compute guarantee is enabled."
        ),
        provider_policy_url="https://hyperbolic.ai/docs/overview/overview",
    ),
    "hixtube": Provider(
        slug="hixtube", name="Hixtube", supports_prepaid=True, supports_byok=False,
        stores_content=False, provider_zero_data_retention=True, provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Hixtube commits to no persistent storage of prompts, outputs or tool content "
            "and no training on customer content. Content-free operational and billing "
            "metadata remain. Prefix/KV caches can remain in volatile memory until eviction "
            "or shutdown; ZDR does not mean immediate per-request memory erasure. "
            "The current inference node is hosted by Verda in Finland through Spheron. "
            "Standard TLS, not verified confidential computing or provider-side E2EE; "
            "the infrastructure operator can access workload memory. "
            "Checkpoint identity, context limits and retirement are declared per route; "
            "high availability has not been established."
        ),
        provider_policy_url="https://hixtube.com/privacy.html",
    ),
    "coralbricks": Provider(
        slug="coralbricks", name="CoralBricks", supports_prepaid=True, supports_byok=False,
        stores_content=True, provider_zero_data_retention=False,
        # Account owner confirmed the organization setting on 2026-10-14.
        # Do not extend this opt-in to unrelated or future BYOK accounts.
        prepaid_zero_data_retention=True,
        prepaid_zero_data_retention_effective_on="2026-10-14",
        provider_confidential_compute=False, provider_e2ee=False,
        provider_headquarters_country="US", renewable_energy_inference=False,
        provider_policy=(
            "Coral Bricks AI Inc. operates its own serving software on leased US infrastructure. "
            "TrustedRouter's account owner confirmed the organization-wide No content + no metadata "
            "setting on October 14, 2026. Zero data retention applies to new requests through "
            "TrustedRouter-funded routes, not every CoralBricks account. Operational counters "
            "and billing records remain; the setting does not purge previously retained data. "
            "No training on customer content. No confidential-compute or E2EE claim. TrustedRouter "
            "disables paid cache retention; free engine prefix caching remains active. "
            "Custom retained-cache TTLs are not supported. Inference is not declared 100% renewable."
        ),
        provider_policy_url="https://trust.coralbricks.ai/",
    ),
    "hetzner": Provider(
        slug="hetzner", name="Hetzner", supports_embeddings=True,
        supports_prepaid=True, supports_byok=False,
        provider_headquarters_country=PROVIDER_JURISDICTION_DE,
        stores_content=False, provider_zero_data_retention=True,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy=(
            "Hetzner publishes EU hosting and zero retention for its Inference API. "
            "This is a provider declaration, not independently attested inference."
        ),
        provider_policy_url="https://docs.hetzner.com/ai/inference-api/data-protection/",
    ),
    "lithosai": Provider(
        slug="lithosai", name="LithosAI", supports_prepaid=True, supports_byok=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy=(
            "Direct LithosAI inference with separate pricing by model and speed tier. "
            "No verified retention, residency or confidential compute claim."
        ),
        provider_policy_url="https://docs.lithosai.com/",
    ),
    "heabsy": Provider(
        slug="heabsy", name="Heabsy", supports_prepaid=True, supports_byok=False,
        # FEYA, s.r.o., Bratislava, Slovakia: https://heabsy.com/terms
        provider_headquarters_country=PROVIDER_JURISDICTION_SK,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy="Heabsy lists this model on its own infrastructure. No retention or confidential compute guarantee on this route.",
        provider_policy_url="https://heabsy.com/privacy",
    ),
    "lebrel": Provider(
        slug="lebrel", name="Lebrel", supports_prepaid=True, supports_byok=False,
        # Lebrel AI, Delaware LLC: https://lebrel.ai/terms
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy="This uses Lebrel's standard API at published list rates. TrustedRouter does not verify the serving hardware or weights on this route.",
        provider_policy_url="https://lebrel.ai/privacy",
    ),
    "openuncensored": Provider(
        slug="openuncensored", name="OpenUncensored", supports_prepaid=True, supports_byok=False,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy="Pinned to OpenUncensored's own servers. No retention or confidential compute guarantee on this route.",
        provider_policy_url="https://openuncensored.com/privacy",
    ),
    "refuseless": Provider(
        slug="refuseless", name="Refuseless", supports_prepaid=True, supports_byok=False,
        # DPLS Systems LLC, Wyoming: https://refuseless.com/terms
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy="Refuseless can send requests to partner providers at peak load. This route does not carry a verified privacy guarantee.",
        provider_policy_url="https://refuseless.com/trust",
    ),
    "river": Provider(
        slug="river", name="River AI", supports_prepaid=True, supports_byok=False,
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy=(
            "Content may be kept for up to 2 days and is not used for training under "
            "River AI's API agreement. No zero data retention, confidential compute, "
            "provider E2EE or inference residency claim."
        ),
        provider_policy_url="https://console.river.ai/terms",
    ),
    "subquadratic": Provider(
        slug="subquadratic", name="Subquadratic", supports_prepaid=True, supports_byok=False,
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy=(
            "Tracked as no-store for reviewed managed routes, not strict ZDR. "
            "Zero data retention is enabled on TrustedRouter's managed Subquadratic organization "
            "since 2026-12-25 (confirmed by 403 zero_data_retention when attempting to create a "
            "stored conversation), covering our managed Chat Completions and Decisions routes, "
            "not other accounts. SubQ always records model, token counts and timing; content "
            "flagged for a possible violation of its terms or usage policy may be kept while it "
            "investigates, or longer when the law requires; and content is not used for training "
            "(https://subq.ai/terms). No confidential compute, provider E2EE or inference residency claim."
        ),
        provider_policy_url="https://docs.subq.ai/using-the-api/data-retention/",
    ),
    "doubleword": Provider(
        slug="doubleword", name="Doubleword", supports_prepaid=True, supports_byok=False, supports_embeddings=True,
        provider_headquarters_country="GB", stores_content=True, provider_zero_data_retention=False,
        prepaid_zero_data_retention=True, prepaid_zero_data_retention_effective_on="2026-12-08",
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy=(
            "Zero data retention applies to reviewed managed realtime routes on TrustedRouter's "
            "ZDR-enabled Doubleword organization, not to batch or independent accounts. "
            "Request and response content is not durably stored; transient memory caching "
            "and operational metadata are permitted. Doubleword may use ZDR-compatible "
            "subprocessors. No attested compute, provider E2EE or inference residency is claimed."
        ),
        provider_policy_url="https://doubleword.ai/zdr-dpa/",
    ),
    "general-reasoning": Provider(
        slug="general-reasoning", name="General Reasoning", supports_prepaid=True, supports_byok=False,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy=(
            "General Reasoning says its API does not store prompts or outputs or use them for training. "
            "TrustedRouter lists this text route as Open, without a verified retention or confidential compute guarantee."
        ),
        provider_policy_url="https://platform.gr.inc/",
    ),
    "lyber": Provider(
        slug="lyber", name="Lyber", supports_prepaid=True, supports_byok=False,
        # Lyber's terms identify Tektonik Labs, LLC as a United States company.
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy=(
            "Direct Lyber chat. Serving operators and cache retention vary by model; "
            "TrustedRouter does not qualify these routes as ZDR or Confidential."
        ),
        provider_policy_url="https://www.lyber.ai/privacy/",
    ),
    "stealth": Provider(
        slug="stealth", name="Stealth", supports_prepaid=True, supports_byok=False,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_headquarters_country="US", renewable_energy_inference=False,
        provider_policy=(
            "Provider-sponsored text preview. The linked general privacy policy does not "
            "establish zero retention for API prompts or outputs. Do not send sensitive data."
        ),
        provider_policy_url="https://www.iubenda.com/privacy-policy/77537026/full-legal",
    ),
    "onton": Provider(
        slug="onton", name="Onton", supports_prepaid=True, supports_byok=False, internal_only=True,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_headquarters_country="US", renewable_energy_inference=False,
        provider_policy=(
            "Ontology Neural is an Open, text-only route. The linked policy covers onton.com "
            "and does not establish model-specific retention terms. TrustedRouter has not "
            "verified zero retention or confidential compute for this endpoint."
        ),
        provider_policy_url="https://www.iubenda.com/privacy-policy/77537026/full-legal",
    ),
    "negbeta": Provider(
        slug="negbeta", name="Negbeta", supports_prepaid=True, supports_byok=False,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_headquarters_country="GB", renewable_energy_inference=False,
        provider_policy=(
            "Negbeta Limited operates its own serving software on rented GPU capacity. "
            "The TrustedRouter route is provider-declared EU-only; this is not an attested "
            "location or a guarantee about other Negbeta routes. No training on customer "
            "content and no prompt/output logging are declared. Current prefix caches are "
            "memory-only, shared per model server, evicted by LRU and cleared on restart. "
            "The published data policy permits future disk-backed prompt caching, so these "
            "routes remain Open, not strict ZDR, Confidential or provider-side E2EE. "
            "Operational metadata is retained for 180 days; IP addresses and user agents "
            "for 30 days. Cloudflare terminates TLS and may process traffic outside the EU. "
            "Renewable electricity coverage is unverified."
        ),
        provider_policy_url="https://negbeta.com/inference/data-policy/",
    ),
    "muna": Provider(
        slug="muna", name="Muna", supports_prepaid=True, supports_byok=False,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_headquarters_country="US", renewable_energy_inference=False,
        provider_policy=(
            "Muna (NatML Inc.) operates its own serving stack on rented US GPUs, "
            "without reselling downstream model APIs. No training on customer content. "
            "Its published zero-retention policy permits incidental content fragments "
            "in diagnostic logs for up to 30 days, so these routes remain Open, "
            "not strict ZDR or confidential/E2EE. Shared prefix and decoded-image "
            "caches are memory-only; prefix caching is not account-isolated. "
            "Request and edge metadata remain for 30 days, billing records for seven years. "
            "Renewable electricity coverage is unknown. Tools support auto/none selection; "
            "required tool selection is not currently supported."
        ),
        provider_policy_url="https://muna.ai/zdr",
    ),
    "greenference": Provider(
        slug="greenference",
        name="Greenference",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_headquarters_country="FR",
        provider_policy=(
            "Greenference SAS's DPA commits to EU-only inference, no persistent "
            "prompt/output storage and no training or secondary use. Shared prefix "
            "caches remain in volatile GPU memory until eviction or instance restart; "
            "they are not account-isolated and have no fixed maximum lifetime. "
            "Content-free operational metadata is retained. Greenference runs its "
            "own serving software on rented EU compute; this is contractual ZDR, "
            "not verified confidential compute or E2EE. Its current electricity "
            "mix is unverified, not a 100% renewable-energy commitment."
        ),
        provider_policy_url="https://greenference.com/legal/dpa",
    ),
    "amazon-bedrock": Provider(
        slug="amazon-bedrock",
        name="Amazon Bedrock",
        supports_prepaid=True,
        supports_byok=True,
        provider_policy=(
            "Direct Amazon Bedrock Mantle inference through the US East (N. Virginia) "
            "regional endpoint. Only exact-priced, account-tested standard-tier models "
            "are enabled. No global or cross-region inference profiles are used. "
            "These routes are Open: no contracted ZDR or confidential-inference "
            "guarantee is asserted. Model-specific data-retention terms apply."
        ),
        provider_policy_url="https://docs.aws.amazon.com/bedrock/latest/userguide/data-protection.html",
        provider_headquarters_country="US",
    ),
    "lyceum": Provider(
        slug="lyceum",
        name="Lyceum",
        supports_prepaid=True,
        supports_byok=False,
        supports_embeddings=True,
        provider_policy=(
            "Lyceum's terms state that inference inputs and outputs are used only "
            "to generate results, are not stored beyond technical necessity, and "
            "are not used for training or analysis. No account-specific ZDR or "
            "verified confidential-compute guarantee is tracked; these routes "
            "remain Open. German company jurisdiction is not a guarantee "
            "that every model executes in the EU."
        ),
        provider_policy_url="https://lyceum.technology/legal/terms/index.html",
        provider_headquarters_country="DE",
    ),
    "regolo": Provider(
        slug="regolo",
        name="Regolo",
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Regolo states that inference prompts and outputs are processed in memory "
            "and discarded, with no reuse for training. This is a provider policy, "
            "not verified confidential compute or provider-side E2EE."
        ),
        provider_policy_url="https://regolo.ai/zero-data-retention/",
        # Seeweb S.r.l., Italian VAT IT02043220603: regolo.ai/privacy-policy/.
        provider_headquarters_country="IT",
        renewable_energy_inference=True,
        energy_policy_url="https://regolo.ai/sustainable-ai/",
    ),
    "scaleway": Provider(
        slug="scaleway",
        name="Scaleway",
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "Scaleway routes are discovered from its authenticated Model as a "
            "Service catalog and priced from Scaleway's first-party EUR price "
            "feed with a bounded FX reserve. No contractual ZDR, confidential-"
            "compute, or E2EE claim is tracked for this account, so these routes "
            "are Open."
        ),
        provider_policy_url="https://www.scaleway.com/en/pricing/model-as-a-service/",
        provider_headquarters_country=PROVIDER_JURISDICTION_FR,
    ),
    "featherless": Provider(
        slug="featherless",
        name="Featherless AI",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Featherless's published privacy policy states that prompts and "
            "completions are neither collected nor stored. Account, payment and "
            "usage metadata, including token counts and sampler settings, may "
            "be retained. This is policy-backed ZDR, not verified confidential "
            "compute or E2EE."
        ),
        provider_policy_url="https://featherless.ai/legal/privacy-policy",
        # Featherless's terms identify the API operator as a Delaware LLC.
        # https://featherless.ai/legal/terms-of-service
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "jina": Provider(
        slug="jina",
        name="Jina AI",
        supports_chat=False,
        supports_embeddings=True,
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "Jina routes are embedding-only and use exact prices from Jina's "
            "authenticated model catalog. No contractual ZDR, confidential-compute, "
            "or E2EE claim is tracked for this account, so these routes are Open."
        ),
        provider_policy_url="https://jina.ai/embeddings/",
        provider_headquarters_country=PROVIDER_JURISDICTION_DE,
    ),
    "ovhcloud": Provider(
        slug="ovhcloud",
        name="OVHcloud",
        supports_prepaid=False,
        supports_byok=False,
        provider_policy=(
            "Not routable: the configured OVH credential is not an AI Endpoints "
            "access token and the live model catalog rejects it. The provider stays "
            "listed while a valid inference token is obtained."
        ),
        provider_policy_url="https://help.ovhcloud.com/csm/en-public-cloud-ai-endpoints-getting-started?id=kb_article_view&sysparm_article=KB0065407",
        provider_headquarters_country=PROVIDER_JURISDICTION_FR,
    ),
    "vultr": Provider(
        slug="vultr",
        name="Vultr",
        supports_prepaid=False,
        supports_byok=False,
        provider_policy=(
            "Not routable: the configured credential is rejected by both Vultr's "
            "account API and Serverless Inference API. Vultr issues a distinct "
            "inference key per subscription; the provider stays listed until that "
            "key is available."
        ),
        provider_policy_url="https://docs.vultr.com/products/serverless-inference/",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "liquid": Provider(
        slug="liquid",
        name="Liquid AI",
        supports_chat=True,
        supports_prepaid=True,
        supports_byok=False,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy="Hosted Liquid AI text generation. No verified retention or compute guarantee.",
        provider_policy_url="https://docs.liquid.ai/api/models",
    ),
    "particle": Provider(
        slug="particle", name="Particle", supports_prepaid=True, supports_byok=False,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy="Default-tier text chat only. No verified retention or compute guarantee.",
        provider_policy_url="https://docs.particle.ai/models-endpoint",
    ),
    "primalabs": Provider(
        slug="primalabs", name="PrimaLabs", supports_prepaid=True, supports_byok=False,
        stores_content=True, provider_zero_data_retention=False,
        provider_confidential_compute=False, provider_e2ee=False,
        provider_policy="Direct text chat. No verified retention or compute guarantee.",
        provider_policy_url="https://docs.primalabs.ai/inference/models",
    ),
    **{
        slug: Provider(
            slug=slug,
            name=f"Decision Models ({tier})",
            supports_chat=False,
            supports_prepaid=tier == "EU",
            internal_only=tier == "Global",
            supports_byok=False,
            stores_content=False,
            provider_policy=(
                "Typed decision models, not chat completions. Decision Models states that its gateway "
                "logs and usage database hold no prompts or outputs, and that it does not train on them. It "
                "does not rule out that content reaches a disk elsewhere, such as in swap or a crash dump. "
                "Operational billing metadata is retained. No confidential-compute or "
                "E2EE claim is made. "
                + ("This route enforces the EU tier; inference stays within the EU."
                   if tier == "EU" else
                   "Global uses spare EU capacity and may use worldwide capacity for opted-in keys; "
                   "it is not an EU residency guarantee.")
            ),
            provider_policy_url="https://decisionmodels.io/legal/privacy",
            provider_headquarters_country="DE",
        )
        for slug, tier in (("decisionmodelsio", "Global"), ("decisionmodelsio-eu", "EU"))
    },
    "typesafe": Provider(
        slug="typesafe",
        name="TypeSafe AI",
        # The vendor of the Jev decision model, reached directly. Jev answers
        # POST /v1/decide only; TypeSafe serves no chat models.
        supports_chat=False,
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "TrustedRouter calls TypeSafe AI's own API for the Jev decision "
            "model. TypeSafe states that it does not train models on customer "
            "data. It offers zero data retention to enterprise customers on "
            "request; that is NOT configured for TrustedRouter's account, so no "
            "ZDR, confidential-compute, or E2EE claim is tracked for this route."
        ),
        provider_policy_url="https://docs.typesafe.ai/legal",
    ),
    "fal": Provider(
        slug="fal",
        name="fal.ai",
        supports_chat=False,
        supports_prepaid=True,
        supports_byok=False,
        provider_policy=(
            "TrustedRouter supports bounded fal image generation and Sand AI "
            "MAGI-2 video generation. The gateway retrieves generated MP4 files "
            "from fal's media host without sending API credentials. "
            "No contractual ZDR, confidential-compute, or E2EE claim is tracked."
        ),
        provider_policy_url="https://fal.ai/models/sand-ai/magi-2/text-to-video/api",
    ),
    "tencent": Provider(
        slug="tencent",
        name="Tencent Cloud TokenHub",
        supports_prepaid=True,
        supports_byok=True,
        supports_embeddings=True,
        provider_policy=(
            "TokenHub's Singapore API uses global resource scheduling, not a "
            "Singapore-only inference guarantee. Only canaried routes with "
            "matching regional USD prices are enabled. No verified contractual "
            "ZDR, confidential-compute, or upstream E2EE claim is tracked."
        ),
        provider_policy_url="https://www.tencentcloud.com/document/product/1300/80632",
    ),
    "baidu": Provider(
        slug="baidu",
        name="Baidu AI Cloud Qianfan",
        supports_prepaid=False,
        supports_byok=False,
        provider_policy=(
            "Credentials are staged for provider discovery, but no canaried route "
            "with exact first-party pricing is published yet. No contractual ZDR, "
            "confidential-compute, or E2EE claim is tracked."
        ),
        provider_policy_url="https://cloud.baidu.com/doc/WENXINWORKSHOP/",
    ),
    "darkbloom": Provider(
        slug="darkbloom",
        name="Darkbloom",
        supports_prepaid=False,
        supports_byok=False,
        provider_policy=(
            "Credentials are staged for provider discovery, but no canaried route "
            "with exact first-party pricing is published yet. No contractual ZDR, "
            "confidential-compute, or E2EE claim is tracked."
        ),
        provider_policy_url="https://darkbloom.dev/",
    ),
    "huggingface": Provider(
        slug="huggingface",
        name="Hugging Face Inference Providers",
        supports_prepaid=False,
        supports_byok=False,
        provider_policy=(
            "Credentials are staged for provider discovery, but no canaried route "
            "with an unambiguous downstream provider and exact price is published. "
            "No contractual ZDR, confidential-compute, or E2EE claim is tracked."
        ),
        provider_policy_url="https://huggingface.co/docs/inference-providers/",
    ),
    "poolside": Provider(
        slug="poolside",
        name="Poolside",
        supports_prepaid=False,
        supports_byok=False,
        provider_policy=(
            "Credentials are staged, but no shared canaried catalog with exact "
            "first-party token pricing is published yet. No contractual ZDR, "
            "confidential-compute, or E2EE claim is tracked."
        ),
        provider_policy_url="https://poolside.ai/",
    ),
    # Cohere — first-party embeddings (embed-v4.0, embed-*-v3.0) plus
    # Command chat models. Embeddings are Cohere's flagship retrieval
    # product; chat is registered but TR currently only catalogs Cohere
    # embedding models. NOT OpenAI-shaped: the enclave talks to Cohere's
    # native POST /v2/embed ({model, texts, input_type, embedding_types})
    # and adapts the response to the OpenAI embeddings envelope.
    "cohere": Provider(
        slug="cohere",
        name="Cohere",
        supports_embeddings=True,
        supports_rerank=True,
        supports_prepaid=True,
        stores_content=True,
        provider_zero_data_retention=False,
        prepaid_zero_data_retention=True,
        provider_policy=(
            "Cohere's ZDR agreement covers reviewed routes on TrustedRouter's "
            "managed account. Customer-supplied keys do not inherit this agreement. "
            "This is not confidential compute or end-to-end encryption."
        ),
        provider_policy_url="https://cohere.com/security",
        # Cohere Inc., 171 John Street, Suite 200, Toronto, ON Canada M5T 1X3,
        # described in its own privacy policy as a Canadian company subject to
        # Canadian federal privacy laws; its terms of use apply Ontario law and
        # place disputes in Toronto courts. https://cohere.com/privacy
        provider_headquarters_country=PROVIDER_JURISDICTION_CA,
    ),
    # Voyage AI — first-party retrieval embeddings (voyage-3-large etc.).
    # OpenAI-shaped: the enclave talks to api.voyageai.com/v1/embeddings with
    # {model, input} and Bearer auth, so the existing OpenAI-compatible
    # embeddings adapter dispatches it by base-URL + key swap.
    "voyage": Provider(
        slug="voyage",
        name="Voyage AI",
        supports_embeddings=True,
        supports_rerank=True,
        supports_prepaid=True,
        stores_content=False,
        provider_zero_data_retention=True,
        provider_policy=(
            "Marked ZDR — Voyage AI does not retain prompt content for "
            "TrustedRouter's configured account and does not train on customer "
            "API data. (Not a confidential-compute/TEE provider.)"
        ),
        provider_policy_url="https://www.voyageai.com/privacy",
        provider_headquarters_country=PROVIDER_JURISDICTION_US,
    ),
    "fortanix": Provider(
        slug="fortanix",
        name="Fortanix",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        provider_zero_data_retention=False,
        prepaid_zero_data_retention=True,
        prepaid_zero_data_retention_effective_on="2026-11-10",
        provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy=(
            "Zero data retention for TrustedRouter's managed GLM-5.3-Flash route, "
            "confirmed by the operator on November 10, 2026. This account-scoped "
            "declaration does not establish provider-wide retention terms, "
            "confidential compute, or provider-side end-to-end encryption."
        ),
        provider_policy_url="https://github.com/Lore-Hex/quill-router/blob/main/docs/providers/fortanix-launch-2026-11-10.md",
    ),
    "maple": Provider(
        slug="maple",
        name="Maple",
        supports_prepaid=True,
        supports_byok=False,
        stores_content=False,
        prepaid_zero_data_retention=True,
        provider_confidential_compute=True,
        provider_e2ee=True,
        provider_policy=(
            "On qualified gateways, the managed DeepSeek V4.1 Flash 1214, DeepSeek V4.1 Flash 1214 Uncensored, "
            "and Inkling 2 Small Uncensored "
            "routes use Maple Transport V2 from inside TrustedRouter's measured enclave. "
            "Each request verifies the Maple front's AWS Nitro attestation and accepts "
            "only a measurement Maple has signed for production or TrustedRouter has "
            "reproduced, the check Maple's own SDK clients run. "
            "The two 1214 checkpoints use separate workers. Amazon Ergo requires an active listing. "
            "Unexpected measurements fail closed; "
            "there is no plaintext fallback. API prompt/response zero retention "
            "was confirmed for TrustedRouter's account on October 28, 2026. "
            "Account and billing metadata are separate from prompt/response content. "
            "These guarantees do not cover Maple saved chats, other models or BYOK."
        ),
        provider_policy_url="https://maple.ai/privacy",
    ),
}

GATEWAY_PREPAID_PROVIDER_SLUGS = frozenset(
    {
        "juice",
        "maple",
        "fortanix",
        "byteplus",
        "abliterate",
        "abliteration",
        "decisionmodelsio",
        "decisionmodelsio-eu",
        "lyceum",
        "amazon-bedrock",
        "greenference",
        "hixtube",
        "muna",
        "negbeta",
        "stealth",
        "general-reasoning",
        "lyber",
        "liquid",
        "particle",
        "primalabs",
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
        "privatemode",
        "telluvian",
        "typesafe",
        "regolo",
        "anthropic",
        "openai",
        "google-ai-studio",
        "google-vertex",
        "cerebras",
        "deepseek",
        "mistral",
        "kimi",
        "zai",
        "together",
        "fireworks",
        # New providers — all OpenAI-compatible chat completions, so
        # the existing enclave OpenAI-shape adapter can dispatch them
        # by switching base URL + auth header.
        "grok",
        "novita",
        # 2026-05-13: Phala re-enabled with the CORRECT confidential-
        # AI key. The 2026-05-12 attempt failed because we were
        # routing via the "redpill" upstream pass-through tier
        # (key 401s on chat completions even though /v1/models 200s)
        # — that key works for catalog browsing but isn't entitled
        # to chat. The fix: cloud.phala.com dashboard issues a
        # separate key for the GPU-TEE-attested confidential-AI
        # tier, stored as PHALA_CONFIDENTIAL_API_KEY → Secret
        # Manager `trustedrouter-phala-confidential-api-key`. The
        # enclave's QUILL_PHALA_SECRET default points at the confidential
        # secret; model ids ship as
        # `phala/<bare>` (per docs.phala.com/phala-cloud/confidential-ai)
        # via phalaModelMap in byok.go. Verified working live with
        # phala/gpt-oss-120b and phala/deepseek-v3.2 returning 200.
        "phala",
        "siliconflow",
        "tinfoil",
        "near-ai",
        "venice",
        # 2026-05-11 batch (all OpenAI-compatible chat completions).
        # All three host google/gemma-4 family which gives TR three
        # independent prepaid routes for the same open-weight model
        # — useful for both price arbitrage in the auto-router and
        # availability isolation when one provider is degraded.
        "parasail",
        "lightning",
        "gmi",
        "deepinfra",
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
        "stepfun",
        "relace",
        "recraft",
        "bfl",
        "decart",
        "wandb",
        "nscale",
        "confidential-ai",
        "scaledown",
        "databricks",
        "zero-g",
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
        "inception",
        "io-net",
        "tencent",
        "scaleway",
        "featherless",
        "sakana",
        "perplexity",
        "krea",
        "elevenlabs",
        "fish-audio",
        "google-cloud-speech",
        "fal",
        "nvidia-nim",
        "jina",
        "nebius",
        "minimax",
        # Alibaba Cloud Model Studio — Frankfurt workspace. The production
        # key is entitled to inference and its provider-native catalog is
        # refreshed from the workspace-scoped /models endpoint.
        "alibaba",
        "azure",
        # Direct asynchronous video APIs. These are handled by provider-native
        # adapters inside the attested gateway, not by the chat adapter.
        "ltx",
        "runway",
        "kling",
        # Cohere — embeddings only for now (native /v2/embed in the enclave).
        "cohere",
        # Voyage — embeddings only (OpenAI-shaped /v1/embeddings in the enclave).
        "voyage",
        # Xiaomi MiMo — OpenAI-compatible chat (api.xiaomimimo.com/v1).
        "xiaomi",
        # Direct Meta Model API, Standard tier only. No ZDR claim.
        "meta",
    }
)

AUTO_MODEL_ID = "trustedrouter/auto"

FREE_MODEL_ID = "trustedrouter/free"

CHEAP_MODEL_ID = "trustedrouter/cheap"

FAST_MODEL_ID = "trustedrouter/fast"

FRONTIER_MODEL_ID = "trustedrouter/frontier"

ADVANCED_MODEL_ID = "trustedrouter/advanced"

PROFESSIONAL_MODEL_ID = "trustedrouter/professional"

EFFICIENT_MODEL_ID = "trustedrouter/efficient"

DEEPSEEK_V4_1_FLASH_1017_MODEL_ID = "deepseek/deepseek-v4.1-flash-1017"
DEEPSEEK_V4_1_FLASH_1214_MODEL_ID = "deepseek/deepseek-v4.1-flash-1214"

# Grade membership, written by the NYTE Token Index refresh
# (nytokenexchange scripts/export_grade_members.py) into data/grade_members.json:
# every model the index puts in each grade that day, most-traded first. Pool
# sells a grade's members at that grade's index price (token_auction.offerable).
GRADE_MEMBERS_PATH = Path(__file__).parent / "data" / "grade_members.json"
_GRADE_ALIASES = {
    "frontier": FRONTIER_MODEL_ID,
    "advanced": ADVANCED_MODEL_ID,
    "professional": PROFESSIONAL_MODEL_ID,
    "efficient": EFFICIENT_MODEL_ID,
}


def _load_grade_members(path: Path = GRADE_MEMBERS_PATH) -> dict[str, tuple[str, ...]]:
    grades = json.loads(path.read_text())["grades"]
    return {alias: tuple(grades[grade]) for grade, alias in _GRADE_ALIASES.items()}


GRADE_MEMBERS: dict[str, tuple[str, ...]] = _load_grade_members()

# Fixed routing pools: the grade's most-traded members, the first preferred and
# the rest fallbacks, so a call (or a Pool order that misses its deadline) never
# falls back to an expensive older model the grade also holds. These aliases do
# not synthesize responses or imply an upstream privacy floor.
ROUTING_POOL_SIZE = 4
TIER_MODEL_ORDERS: dict[str, tuple[str, ...]] = {
    alias: members[:ROUTING_POOL_SIZE] for alias, members in GRADE_MEMBERS.items()
}

EU_MODEL_ID = "trustedrouter/eu"

ZDR_MODEL_ID = "trustedrouter/zdr"

E2E_MODEL_ID = "trustedrouter/e2e"

CONFIDENTIAL_MODEL_ID = "trustedrouter/confidential"

# "Verified" is the preferred public name for the e2e pool (2026-12-10);
# confidential and e2e stay as synonyms.
VERIFIED_MODEL_ID = "trustedrouter/verified"

TRUSTED_MODEL_ID = "trustedrouter/trusted"

# Upstream privacy floors enforced by routing aliases. Keep this as the single
# source of truth for authorization, public catalog copy, and recommendation
# surfaces. General-purpose aliases such as auto and cheap intentionally have
# no implicit privacy floor; callers can add provider.min_privacy explicitly.
ROUTING_MODEL_MIN_PRIVACY_TIERS: dict[str, int] = {
    ZDR_MODEL_ID: PRIVACY_TIER_ZERO_RETENTION,
    E2E_MODEL_ID: PRIVACY_TIER_CONFIDENTIAL,
    TRUSTED_MODEL_ID: PRIVACY_TIER_TRUSTED,
}

MONITOR_MODEL_ID = "trustedrouter/monitor"

DEEPSEEK_V4_PRO_0423_MODEL_ID = "deepseek/deepseek-v4-pro-0423"

DEEPSEEK_V4_PRO_0813_MODEL_ID = "deepseek/deepseek-v4-pro-0813"

MISTRAL_LARGE_MODEL_ID = "mistralai/mistral-large"

ARCHIMEDES_1_0_MODEL_ID = "trustedrouter/archimedes-1.0"
# Archimedes 1.0 serves Mistral's flagship. Mistral stopped listing
# mistral-large-latest on 2026-11-01; its docs name Mistral Large 4 as the
# flagship and as the successor to Large 3 and Medium 3.5
# (https://docs.mistral.ai/getting-started/models/models_overview/).
ARCHIMEDES_1_0_BACKING_MODEL_ID = "mistralai/mistral-large-4"

# TrustedRouter's named decision models for POST /v1/decide: one stable, short
# name per tuned configuration, so a caller picks "the fast one" or "the cheap
# one" without tracking which open model and host currently wins. The names
# rhyme with Jev, the hosted decision model they sit beside; the first letter
# is the family (t for TrustedRouter's flagship, m Mercury, z Z.ai's GLM, l
# Llama, g Gemini, d DeepSeek, o gpt-oss). Gemma is "gemmev": it was mev-1.0 for
# a few hours on 2026-09-20, before Mercury took that name.
TREV_1_0_MODEL_ID = "trustedrouter/trev-1.0"
TREV_1_0_BACKING_MODEL_ID = "openai/gpt-oss-120b"
MEV_1_0_MODEL_ID = "trustedrouter/mev-1.0"
ZEV_1_0_MODEL_ID = "trustedrouter/zev-1.0"
LEV_1_0_MODEL_ID = "trustedrouter/lev-1.0"
GEV_1_0_MODEL_ID = "trustedrouter/gev-1.0"
DEV_1_0_MODEL_ID = "trustedrouter/dev-1.0"
OEV_1_0_MODEL_ID = "trustedrouter/oev-1.0"
GEMMEV_1_0_MODEL_ID = "trustedrouter/gemmev-1.0"

# The decide route's name. "alpha" because the contract may still change. The
# attested gateway also answers the paths in DECIDE_PATH_ALIASES (its
# isDecidePath is the authority; this list is what the docs promise).
DECIDE_PATH = "/api/alpha/decide"
DECIDE_PATH_ALIASES: tuple[tuple[str, str], ...] = (
    ("/api/decide", "the same name, for when it leaves alpha"),
    ("/v1/decide", "where this route was first published"),
    ("/v1/evaluate", "Vercel AI Gateway and the AI SDK"),
    ("/api/alpha/decisions", "OpenRouter's Decisions API"),
    ("/api/decisions", "the same, for when it leaves alpha"),
)


# Other routers' names for a hosted decision model. The attested gateway
# rewrites these to the TrustedRouter id before it picks the hosted path (its
# decide.ModelAliases is the authority); a gateway built before an entry
# passes the caller's spelling through, and authorize answers it with the id
# to send instead of calling it unknown.
DECIDE_MODEL_ALIASES: dict[str, str] = {
    "typesafe/jev-1.13": "typesafe-ai/jev",  # OpenRouter's Decisions API
}


def decide_url(api_base_url: str) -> str:
    """The decide route on the API host: it sits beside /v1, not under it."""
    return api_base_url.rstrip("/").removesuffix("/v1") + DECIDE_PATH


class NamedDecisionModel(NamedTuple):
    id: str
    name: str
    backing_model_id: str
    # The ONLY hosts this name may run on, in order. The chain is part of what
    # the name means (and of its advertised price): the same weights on another
    # host are a different product. trev-1.0 is sold on speed, and gpt-oss-120b
    # on DeepInfra takes 3.7 s against Cerebras' 353 ms; Cerebras is heavily
    # rate limited, hence a chain rather than one host (measured medians, in
    # order: 353, 522, 941, 1125 ms). A host joins a chain only after it has been
    # measured there, and only if it is fast enough to be the same product:
    # zev (on GLM 5.2 Fast) was Fireworks 340-468 ms then Baseten 616 ms; lev was SambaNova 371-450
    # ms, Parasail 927 ms, Together 1576 ms. dev is Wafer 1371 ms, DeepInfra
    # 1858 ms, W&B 1987 ms: measured end to end through TrustedRouter's
    # /api/alpha/decide on 2026-09-25, each provider pinned with fallbacks off.
    # enclave-go/internal/llm/decide_live_test.go: 8 tickets, 29 checks, 3 passes;
    # each host passed 87/87 checks with 24/24 valid calls. Telnyx passed
    # at 1516 ms but would double the advertised output price; slower perfect
    # hosts and hosts with errors or missed checks were excluded.
    # gemmev moved to Gemma 4 26B A4B on 2026-09-28, when DeepInfra dropped
    # Gemma 4 E4B, its only host. Measured the same way, each host pinned, in
    # three runs that day (two of them after the gateway tuned the model), 72
    # calls per host: nextbit 1760 ms median and 2260 ms p90, W&B 1940 and 2936,
    # io.net 1964 and 2701; every host 87/87 with 24/24 valid calls in every run.
    # One run alone had W&B first (1387 ms), so the order comes from all three.
    # SiliconFlow also passed (2034 ms) but would raise the advertised price 40%.
    # Makora, Scaleway and Cloudflare think by default (about 1,000 output tokens
    # a decision, 5-15x the cost) and were excluded; Gemma 4 31B Turbo scored
    # 84/87.
    # lev moved to W&B, Parasail, IO Intelligence on 2026-11-28: SambaNova
    # delisted Llama 3.3 70B (retired 2026-11-26) and Together's leg retired
    # on 2026-10-22, which left Parasail alone. The same 8 tickets and 29
    # checks were run that day through /api/alpha/decide, each host pinned
    # with fallbacks off. W&B, IO Intelligence, Scaleway and Parasail each
    # scored 58/58 in client-side timing. W&B was fastest or near fastest
    # with the tightest tail: its host-time median, from the gateway's
    # request_end records, was 805 ms over 13 joined samples, 853 ms at
    # most. Parasail had a 3.4 s p90 in one run. Scaleway would raise lev's
    # price by about 45%; Telnyx (1803 ms) and AkashML (2088 ms) were too
    # slow, and Tinfoil answered 502 to every call.
    # The rest are pinned to the single host they were measured on. The
    # attested gateway asks for exactly this chain and authorize enforces it,
    # so neither side can widen it alone.
    chain: tuple[str, ...]


NAMED_DECISION_MODELS: tuple[NamedDecisionModel, ...] = (
    NamedDecisionModel(
        TREV_1_0_MODEL_ID,
        "TrustedRouter Trev 1.0",
        TREV_1_0_BACKING_MODEL_ID,
        ("cerebras", "sambanova", "fireworks", "together"),
    ),
    # Mercury 3 since 2026-10-27: Inception, its only host, retires Mercury 2
    # on 2026-11-15. Reasoning off: 370 ms median, 8/8 valid and 29/29 on the
    # eval. At "low" effort it reasons past the budget, so the name stays off.
    NamedDecisionModel(
        MEV_1_0_MODEL_ID, "TrustedRouter Mev 1.0", "inception/mercury-3", ("inception",)
    ),
    # GLM 5.3 Fast since 2026-11-25: Baseten, GLM 5.2 Fast's last host, retires
    # it on 2026-12-24 01:00 UTC and names GLM 5.3 Fast as the successor.
    # Fireworks and Baseten both serve 5.3 Fast at 5.2 Fast's list price, with
    # the same 1M window, tools and reasoning, so the name and chain stay.
    # Fireworks refuses reasoning OFF for 5.3 Fast, so the attested gateway
    # drives it at "low" effort: 29/29, 8/8 valid, 0.7-1.1 s end to end
    # through /api/alpha/decide with Fireworks pinned. Baseten answered 529
    # (overloaded) at any effort that day, so its leg is not yet measured.
    NamedDecisionModel(
        ZEV_1_0_MODEL_ID, "TrustedRouter Zev 1.0", "z-ai/glm-5.3-fast", ("fireworks", "baseten")
    ),
    NamedDecisionModel(
        LEV_1_0_MODEL_ID,
        "TrustedRouter Lev 1.0",
        "meta-llama/llama-3.3-70b-instruct",
        ("wandb", "parasail", "io-net"),
    ),
    NamedDecisionModel(
        GEV_1_0_MODEL_ID,
        "TrustedRouter Gev 1.0",
        "google/gemini-3.1-flash-lite",
        ("google-ai-studio",),
    ),
    NamedDecisionModel(
        DEV_1_0_MODEL_ID,
        "TrustedRouter Dev 1.0",
        "deepseek/deepseek-v4.1-flash",
        ("wafer", "deepinfra", "wandb"),
    ),
    NamedDecisionModel(
        OEV_1_0_MODEL_ID, "TrustedRouter Oev 1.0", "openai/gpt-oss-20b", ("deepinfra",)
    ),
    NamedDecisionModel(
        GEMMEV_1_0_MODEL_ID,
        "TrustedRouter Gemmev 1.0",
        "google/gemma-4-26b-a4b-it",
        ("nextbit", "wandb", "io-net"),
    ),
)

# Private proxy aliases select one ordinary catalog model without publishing
# the backing model/provider in customer-visible responses or catalog metadata.
# Billing and provider fallback still use the concrete target internally.
PRIVATE_PROXY_MODEL_TARGETS: dict[str, str] = {
    ARCHIMEDES_1_0_MODEL_ID: ARCHIMEDES_1_0_BACKING_MODEL_ID,
    **{named.id: named.backing_model_id for named in NAMED_DECISION_MODELS},
}

NAMED_DECISION_MODEL_PROVIDERS: dict[str, tuple[str, ...]] = {
    named.id: named.chain for named in NAMED_DECISION_MODELS
}


def offers_chat(model: Model) -> bool:
    """Can a caller use this model on the chat routes?

    Not `Model.supports_chat` for a named decision model. The name keeps that
    flag because authorize routes the chat model behind it through the chat
    machinery, but it is served on POST /v1/decide only. Everything that OFFERS
    models for chat -- the public catalog, the pickers, the model pages, the
    pools the meta-routers draw from -- asks this, so a name cannot be offered
    somewhere that then refuses it.
    """
    return (
        model.supports_chat
        and model.id not in NAMED_DECISION_MODEL_PROVIDERS
        and model.id != POLYPHEMUS_MODEL_ID
    )

SOCRATES_1_0_MODEL_ID = "trustedrouter/socrates-1.0"

SOCRATES_1_1_MODEL_ID = "trustedrouter/socrates-1.1"

SOCRATES_2_0_MODEL_ID = "trustedrouter/socrates-2.0"
SOCRATES_3_0_MODEL_ID = "trustedrouter/socrates-3.0"

SOCRATES_MODEL_ID = "trustedrouter/socrates"

ADVISOR_MODEL_ID = "trustedrouter/advisor"

SUBAGENT_MODEL_ID = "trustedrouter/subagent"

ARISTOTLE_1_0_MODEL_ID = "trustedrouter/aristotle-1.0"

ARISTOTLE_1_1_MODEL_ID = "trustedrouter/aristotle-1.1"

ARISTOTLE_2_0_MODEL_ID = "trustedrouter/aristotle-2.0"

ARISTOTLE_MODEL_ID = "trustedrouter/aristotle"

PLATO_1_0_MODEL_ID = "trustedrouter/plato-1.0"

PLATO_3_0_MODEL_ID = "trustedrouter/plato-3.0"
PLATO_4_0_MODEL_ID = "trustedrouter/plato-4.0"

PLATO_MODEL_ID = "trustedrouter/plato"

PLATO_PRO_1_0_MODEL_ID = "trustedrouter/plato-pro-1.0"

PLATO_PRO_2_0_MODEL_ID = "trustedrouter/plato-pro-2.0"

PLATO_PRO_MODEL_ID = "trustedrouter/plato-pro"

SOCRATES_PRO_1_0_MODEL_ID = "trustedrouter/socrates-pro-1.0"

SOCRATES_PRO_MODEL_ID = "trustedrouter/socrates-pro"

SOCRATES_PRO_PLUS_1_0_MODEL_ID = "trustedrouter/socrates-pro-plus-1.0"

SOCRATES_PRO_PLUS_MODEL_ID = "trustedrouter/socrates-pro-plus"

OPEN_PATCHER_S1_MODEL_ID = "trustedrouter/openpatcher-s1"

OPEN_PATCHER_S2_MODEL_ID = "trustedrouter/openpatcher-s2"

OPEN_PATCHER_S3_MODEL_ID = "trustedrouter/openpatcher-s3"

OPEN_PATCHER_A1_MODEL_ID = "trustedrouter/openpatcher-a1"

OPEN_PATCHER_FAST1_MODEL_ID = "trustedrouter/openpatcher-fast1"

OPEN_PATCHER_G1_MODEL_ID = "trustedrouter/openpatcher-g1"

OPEN_PATCHER_G2_MODEL_ID = "trustedrouter/openpatcher-g2"

OPEN_PATCHER_G3_MODEL_ID = "trustedrouter/openpatcher-g3"

ATHENA_MODEL_ID = "trustedrouter/athena"

ATHENA_1_0_MODEL_ID = "trustedrouter/athena-1.0"

ATHENA_2_0_MODEL_ID = "trustedrouter/athena-2.0"

LIBERTY_1_0_MODEL_ID = "trustedrouter/liberty-1.0"

LIBERTY_1_0_1M_MODEL_ID = "trustedrouter/liberty-1.0-1m"

LIBERTY_2_0_MODEL_ID = "trustedrouter/liberty-2.0"

PARASAIL_LIBERTY_2_0_MODEL_ID = "parasail/liberty-2.0"

LIBERTY_3_0_MODEL_ID = "trustedrouter/liberty-3.0"

LIBERTY_4_0_MODEL_ID = "trustedrouter/liberty-4.0"

LIBERTY_4_1_MODEL_ID = "trustedrouter/liberty-4.1"

US_PROVIDER_ONLY_MODEL_IDS = frozenset(
    {
        OPEN_PATCHER_S1_MODEL_ID,
        OPEN_PATCHER_A1_MODEL_ID,
        OPEN_PATCHER_FAST1_MODEL_ID,
        OPEN_PATCHER_G1_MODEL_ID,
        ATHENA_1_0_MODEL_ID,
        ATHENA_2_0_MODEL_ID,
        ATHENA_MODEL_ID,
        LIBERTY_4_0_MODEL_ID,
        LIBERTY_4_1_MODEL_ID,
    }
)

SYNTH_MODEL_ID = "trustedrouter/synth"

IRIS_MODEL_ID = "trustedrouter/iris"

PROMETHEUS_MODEL_ID = "trustedrouter/prometheus"

ZEUS_MODEL_ID = "trustedrouter/zeus"

IRIS_1_0_MODEL_ID = "trustedrouter/iris-1.0"

IRIS_2_0_MODEL_ID = "trustedrouter/iris-2.0"

IRIS_3_0_MODEL_ID = "trustedrouter/iris-3.0"

PROMETHEUS_1_0_MODEL_ID = "trustedrouter/prometheus-1.0"

PROMETHEUS_1_0_1M_MODEL_ID = "trustedrouter/prometheus-1.0-1m"

PROMETHEUS_2_0_MODEL_ID = "trustedrouter/prometheus-2.0"

PROMETHEUS_3_0_MODEL_ID = "trustedrouter/prometheus-3.0"
PROMETHEUS_4_0_MODEL_ID = "trustedrouter/prometheus-4.0"

ZEUS_1_0_MODEL_ID = "trustedrouter/zeus-1.0"

ZEUS_1_0_MINI_MODEL_ID = "trustedrouter/zeus-1.0-mini"

ZEUS_2_0_MODEL_ID = "trustedrouter/zeus-2.0"
ZEUS_3_0_MODEL_ID = "trustedrouter/zeus-3.0"

SYNTH_CODE_MODEL_ID = "trustedrouter/synth-code"

IRIS_CODE_MODEL_ID = "trustedrouter/iris-code"

PROMETHEUS_CODE_MODEL_ID = "trustedrouter/prometheus-code"

ZEUS_CODE_MODEL_ID = "trustedrouter/zeus-code"

IRIS_CODE_1_0_MODEL_ID = "trustedrouter/iris-code-1.0"

PROMETHEUS_CODE_1_0_MODEL_ID = "trustedrouter/prometheus-code-1.0"

ZEUS_CODE_1_0_MODEL_ID = "trustedrouter/zeus-code-1.0"

FUSION_MODEL_ID = "trustedrouter/fusion"

FUSION_CODE_MODEL_ID = "trustedrouter/fusion-code"

SELECTOR_MODEL_ID = "trustedrouter/selector"

MAPREDUCE_MODEL_ID = "trustedrouter/mapreduce"

META_MODEL_IDS = frozenset(
    {
        POLYPHEMUS_MODEL_ID,
        "trustedrouter/green",
        AUTO_MODEL_ID,
        FREE_MODEL_ID,
        CHEAP_MODEL_ID,
        FAST_MODEL_ID,
        *TIER_MODEL_ORDERS,
        EU_MODEL_ID,
        ZDR_MODEL_ID,
        E2E_MODEL_ID,
        CONFIDENTIAL_MODEL_ID,
        VERIFIED_MODEL_ID,
        TRUSTED_MODEL_ID,
        MONITOR_MODEL_ID,
        ARCHIMEDES_1_0_MODEL_ID,
        SOCRATES_1_0_MODEL_ID,
        SOCRATES_1_1_MODEL_ID,
        SOCRATES_2_0_MODEL_ID,
        SOCRATES_3_0_MODEL_ID,
        SOCRATES_MODEL_ID,
        ADVISOR_MODEL_ID,
        SUBAGENT_MODEL_ID,
        ARISTOTLE_1_0_MODEL_ID,
        ARISTOTLE_1_1_MODEL_ID,
        ARISTOTLE_2_0_MODEL_ID,
        ARISTOTLE_MODEL_ID,
        PLATO_1_0_MODEL_ID,
        PLATO_3_0_MODEL_ID,
        PLATO_4_0_MODEL_ID,
        PLATO_MODEL_ID,
        PLATO_PRO_1_0_MODEL_ID,
        PLATO_PRO_2_0_MODEL_ID,
        PLATO_PRO_MODEL_ID,
        SOCRATES_PRO_1_0_MODEL_ID,
        SOCRATES_PRO_MODEL_ID,
        SOCRATES_PRO_PLUS_1_0_MODEL_ID,
        SOCRATES_PRO_PLUS_MODEL_ID,
        OPEN_PATCHER_S1_MODEL_ID,
        OPEN_PATCHER_S2_MODEL_ID,
        OPEN_PATCHER_S3_MODEL_ID,
        OPEN_PATCHER_A1_MODEL_ID,
        OPEN_PATCHER_FAST1_MODEL_ID,
        OPEN_PATCHER_G1_MODEL_ID,
        OPEN_PATCHER_G2_MODEL_ID,
        OPEN_PATCHER_G3_MODEL_ID,
        ATHENA_1_0_MODEL_ID,
        ATHENA_2_0_MODEL_ID,
        ATHENA_MODEL_ID,
        LIBERTY_1_0_MODEL_ID,
        LIBERTY_1_0_1M_MODEL_ID,
        LIBERTY_2_0_MODEL_ID,
        PARASAIL_LIBERTY_2_0_MODEL_ID,
        LIBERTY_3_0_MODEL_ID,
        LIBERTY_4_0_MODEL_ID,
        LIBERTY_4_1_MODEL_ID,
        SYNTH_MODEL_ID,
        IRIS_MODEL_ID,
        PROMETHEUS_MODEL_ID,
        ZEUS_MODEL_ID,
        IRIS_1_0_MODEL_ID,
        IRIS_2_0_MODEL_ID,
        IRIS_3_0_MODEL_ID,
        PROMETHEUS_1_0_MODEL_ID,
        PROMETHEUS_1_0_1M_MODEL_ID,
        PROMETHEUS_2_0_MODEL_ID,
        PROMETHEUS_3_0_MODEL_ID,
        PROMETHEUS_4_0_MODEL_ID,
        ZEUS_1_0_MODEL_ID,
        ZEUS_1_0_MINI_MODEL_ID,
        ZEUS_2_0_MODEL_ID,
        ZEUS_3_0_MODEL_ID,
        SYNTH_CODE_MODEL_ID,
        IRIS_CODE_MODEL_ID,
        PROMETHEUS_CODE_MODEL_ID,
        ZEUS_CODE_MODEL_ID,
        IRIS_CODE_1_0_MODEL_ID,
        PROMETHEUS_CODE_1_0_MODEL_ID,
        ZEUS_CODE_1_0_MODEL_ID,
        FUSION_MODEL_ID,
        FUSION_CODE_MODEL_ID,
        SELECTOR_MODEL_ID,
        MAPREDUCE_MODEL_ID,
    }
)

ORCHESTRATION_PRIMITIVE_NAMES = frozenset(
    {
        "advisor",
        "synth",
        "selector",
        "mapreduce",
        "subagent",
    }
)

ORCHESTRATION_PRIMITIVE_BY_MODEL_ID: dict[str, str] = {
    ADVISOR_MODEL_ID: "advisor",
    SUBAGENT_MODEL_ID: "subagent",
    SYNTH_MODEL_ID: "synth",
    SYNTH_CODE_MODEL_ID: "synth",
    FUSION_MODEL_ID: "synth",
    FUSION_CODE_MODEL_ID: "synth",
    SELECTOR_MODEL_ID: "selector",
    MAPREDUCE_MODEL_ID: "mapreduce",
}

CANONICAL_ORCHESTRATION_MODEL_ID: dict[str, str] = {
    SOCRATES_MODEL_ID: SOCRATES_3_0_MODEL_ID,
    ARISTOTLE_MODEL_ID: ARISTOTLE_2_0_MODEL_ID,
    PLATO_MODEL_ID: PLATO_4_0_MODEL_ID,
    PLATO_PRO_MODEL_ID: PLATO_PRO_2_0_MODEL_ID,
    SOCRATES_PRO_MODEL_ID: SOCRATES_PRO_1_0_MODEL_ID,
    SOCRATES_PRO_PLUS_MODEL_ID: SOCRATES_PRO_PLUS_1_0_MODEL_ID,
    IRIS_MODEL_ID: IRIS_3_0_MODEL_ID,
    PROMETHEUS_MODEL_ID: PROMETHEUS_4_0_MODEL_ID,
    ZEUS_MODEL_ID: ZEUS_3_0_MODEL_ID,
    ATHENA_MODEL_ID: ATHENA_2_0_MODEL_ID,
    IRIS_CODE_MODEL_ID: IRIS_CODE_1_0_MODEL_ID,
    PROMETHEUS_CODE_MODEL_ID: PROMETHEUS_CODE_1_0_MODEL_ID,
    ZEUS_CODE_MODEL_ID: ZEUS_CODE_1_0_MODEL_ID,
    FUSION_MODEL_ID: SYNTH_MODEL_ID,
    FUSION_CODE_MODEL_ID: SYNTH_CODE_MODEL_ID,
}

# Public routing aliases resolve before candidate selection. Keep this map
# separate from the orchestration aliases above: these names select the same
# routing policy, not a versioned orchestration preset.
ROUTING_MODEL_ALIAS_TARGETS: dict[str, str] = {
    CONFIDENTIAL_MODEL_ID: E2E_MODEL_ID,
    VERIFIED_MODEL_ID: E2E_MODEL_ID,
}

ORCHESTRATION_LEGACY_ALIAS_MODEL_IDS = frozenset({FUSION_MODEL_ID, FUSION_CODE_MODEL_ID})

ORCHESTRATION_ROLLING_ALIAS_MODEL_IDS = frozenset(
    {
        SOCRATES_MODEL_ID,
        ARISTOTLE_MODEL_ID,
        PLATO_MODEL_ID,
        PLATO_PRO_MODEL_ID,
        SOCRATES_PRO_MODEL_ID,
        SOCRATES_PRO_PLUS_MODEL_ID,
        IRIS_MODEL_ID,
        PROMETHEUS_MODEL_ID,
        ZEUS_MODEL_ID,
        ATHENA_MODEL_ID,
        IRIS_CODE_MODEL_ID,
        PROMETHEUS_CODE_MODEL_ID,
        ZEUS_CODE_MODEL_ID,
    }
)

ORCHESTRATION_PRIMITIVE_MODEL_IDS = frozenset(
    {
        ADVISOR_MODEL_ID,
        SUBAGENT_MODEL_ID,
        SYNTH_MODEL_ID,
        SYNTH_CODE_MODEL_ID,
        SELECTOR_MODEL_ID,
        MAPREDUCE_MODEL_ID,
    }
)

# What a request naming each orchestration primitive must configure before the
# gateway will run it. Each entry is one requirement, and every requirement in
# a list must be met. A primitive with an empty list has built-in defaults and
# serves a bare chat request (one user message, no configuration).
# Source: quill-cloud-proxy enclave validateGenericFusionConfig (synth,
# synth-code, selector), validateGenericAdvisorConfig (advisor) and the
# controller_model check in subagent.go. trustedrouter/mapreduce falls back to
# its built-in mapper and reducer models.
ORCHESTRATION_PRIMITIVE_REQUIRED_CONFIGURATION: dict[str, tuple[str, ...]] = {
    SYNTH_MODEL_ID: ("preset or analysis_models",),
    SYNTH_CODE_MODEL_ID: ("preset or analysis_models",),
    SELECTOR_MODEL_ID: ("selector_models, preset or analysis_models",),
    ADVISOR_MODEL_ID: ("worker_models", "advisor_models"),
    SUBAGENT_MODEL_ID: ("controller_model",),
    MAPREDUCE_MODEL_ID: (),
}


def required_orchestration_configuration(model_id: str) -> tuple[str, ...]:
    """Configuration a request naming this model must carry; empty if none."""
    return ORCHESTRATION_PRIMITIVE_REQUIRED_CONFIGURATION.get(model_id, ())


def serves_bare_chat(model: Model) -> bool:
    """Does a plain chat request (no tools, no configuration) succeed?

    `offers_chat` says the chat routes accept the model at all. An
    orchestration primitive without defaults is accepted there only with its
    configuration; a bare request gets 400. Catalog `supports_chat` and the
    chat pickers ask this, so they never offer a model that refuses the
    request they send.
    """
    return offers_chat(model) and not required_orchestration_configuration(model.id)


EU_FOCUSED_PROVIDER_ORDER: tuple[str, ...] = (
    "decisionmodelsio-eu",
    "mistral",
    "nextbit-eu",
    "regolo",
    "google-vertex",
    "openai",
    "anthropic",
    "tinfoil",
    "venice",
    "phala",
    "deepinfra",
    "nebius",
    "together",
    "cerebras",
)

US_FOCUSED_PROVIDER_ORDER: tuple[str, ...] = (
    "openai",
    "google-vertex",
    "google-ai-studio",
    "anthropic",
    "together",
    "fireworks",
    "baseten",
    "groq",
    "cerebras",
    "tinfoil",
    "deepinfra",
    "amazon-bedrock",
    "azure",
    "xai",
)

# The default `trustedrouter/auto` ladder — a PREFERENCE order, not a
# guarantee. The guarantee lives in routing: a request carrying
# provider.min_privacy or provider.jurisdiction filters this list BEFORE any
# provider is contacted, and 400s if nothing qualifies. So an entry that
# cannot satisfy a given request is never called for that request; it simply
# is not a candidate.
#
# Properties pinned by tests rather than trusted to review:
#
#   1. Privacy and jurisdiction requirements are applied before authorization;
#      an incompatible leading model is skipped rather than silently weakening
#      a caller's requested policy.
#   2. The ladder spans MORE THAN ONE provider. The leaders have many
#      serving providers and are followed by independent model families.
#
# Order: the newest DeepSeek Flash, which many hosts serve at a low price, then
# the current low-priced models of other labs. No dear model belongs here: the
# dearest route sets the credit hold of every request (authorize_candidates.py),
# so one would turn small balances away. Replace a member when its lab releases
# a better one: provider-catalog-health.yml reports it
# (tests/test_routing_pool_models.py).
#
# Anthropic sits at the BOTTOM deliberately. Its own endpoints are
# PRIVACY_TIER_STANDARD (not zero-retention), so they are filtered out of any
# request that demands ZDR. It remains a capable last-resort fallback for
# requests with no privacy floor, and moves up on its own merits the moment
# its endpoint tier is raised.
DEFAULT_AUTO_MODEL_ORDER = [
    DEEPSEEK_V4_1_FLASH_1214_MODEL_ID,
    "z-ai/glm-5.3-flash",
    DEEPSEEK_V4_1_FLASH_1017_MODEL_ID,
    "minimax/minimax-m3.1-flash",
    "openai/gpt-6-luna",
    "google/gemini-3.5-flash-lite",
    # Of the models from American labs here, the one that hosts everywhere
    # serve without keeping prompts.
    "openai/gpt-oss-120b",
    "anthropic/claude-haiku-5.5",
]

# Released orchestration presets are immutable. Never change the component
# graph behind a versioned model ID; introduce a new preset version and move
# only its rolling alias. This is especially important for G1/G2 and the
# historical 0423 DeepSeek graphs used below.
SYNTH_IRIS_1_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k2.6",
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
)

SYNTH_BUDGET_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k2.6",
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
)

SYNTH_IRIS_2_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k3",
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
)

SYNTH_IRIS_3_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k3",
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
)

SYNTH_PROMETHEUS_1_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k2.6",
    "z-ai/glm-5.2",
    "google/gemma-4-31b-it",
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
)

SYNTH_QUALITY_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k2.6",
    "z-ai/glm-5.2",
    "google/gemma-4-31b-it",
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
)

# Every member must serve the 1M window this model advertises, by its catalog
# window (#966). Routing does not filter a member's hosts by capacity.
SYNTH_QUALITY_1M_MODEL_ORDER = (
    "minimax/minimax-m3",
    "xiaomi/mimo-v2.5-pro",
    "z-ai/glm-5.2",
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
)
# A member whose catalog window falls below this leaves the panel; the rest
# keep their order.
SYNTH_QUALITY_1M_MIN_MEMBER_CONTEXT = 1_000_000

SYNTH_PROMETHEUS_2_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k3",
    "z-ai/glm-5.2",
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
    "xiaomi/mimo-v2.5-pro",
)

SYNTH_PROMETHEUS_3_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k3",
    "z-ai/glm-5.2",
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
    "xiaomi/mimo-v2.5-pro",
)

DEEPSEEK_V4_1_FLASH_MODEL_ID = "deepseek/deepseek-v4.1-flash"
MIMO_2_6_PRO_MODEL_ID = "xiaomi/mimo-v2.6-pro"

# Kimi K3 -> Kimi K3.1 Pro on 2026-11-05, mirroring the gateway graph.
SYNTH_PROMETHEUS_4_MODEL_ORDER = (
    MIMO_2_6_PRO_MODEL_ID,
    "z-ai/glm-5.3",
    "moonshotai/kimi-k3.1-pro",
    DEEPSEEK_V4_1_FLASH_MODEL_ID,
    "minimax/minimax-m3",
    "qwen/qwen3.8-2.4t-a95b",
)

SYNTH_ZEUS_3_MODEL_ORDER = (
    "openai/gpt-6-astra",
    "anthropic/claude-fable-5.1",
    "google/gemini-3.8-flash",
    MIMO_2_6_PRO_MODEL_ID,
    "z-ai/glm-5.3",
    "moonshotai/kimi-k3",
    DEEPSEEK_V4_1_FLASH_MODEL_ID,
)

LIBERTY_1_0_MODEL_ORDER = (
    "thinkingmachines/inkling",
    "nvidia/nemotron-3-ultra-550b-a55b",
    "google/gemma-4-31b-it",
)

LIBERTY_1_0_1M_MODEL_ORDER = (
    "thinkingmachines/inkling-1m",
    "nvidia/nemotron-3-ultra-550b-a55b",
)

# The panel; Muse Spark Open also fuses it, backed up by Beam then Nemotron.
# Every member runs on a US-headquartered route: Muse Spark and Beam serve 1M,
# and Nemotron 3 Ultra (256K, replaced Nemotron 3.5 Super on 2026-11-07) sits
# out requests too long for its window.
LIBERTY_4_0_MODEL_ORDER = (
    "nvidia/nemotron-3-ultra-550b-a55b",
    "reflection/beam-1.0",
    "meta-models/muse-spark-open",
)

# Liberty 4.0's panel plus Thinking Machines' Inkling 2 Small (weights public
# under Apache-2.0 on 2026-11-12). Inkling 2 Small also fuses first, backed up
# by Muse Spark, Beam, then Nemotron. The gateway pins Inkling 2 Small to
# Cloudflare Workers AI's US 1M route.
LIBERTY_4_1_MODEL_ORDER = (
    *LIBERTY_4_0_MODEL_ORDER,
    "thinkingmachines/inkling-2-small",
)

SYNTH_FRONTIER_1_MODEL_ORDER = (
    "anthropic/claude-opus-4.8",
    "openai/gpt-5.5",
    "google/gemini-3.1-pro-preview",
    "google/gemini-3.5-flash",
    "minimax/minimax-m3",
    "z-ai/glm-5.2",
    "xiaomi/mimo-v2.5-pro",
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
)

SYNTH_FRONTIER_MINI_MODEL_ORDER = (
    "google/gemini-3.1-pro-preview",
    "google/gemini-3.5-flash",
    "minimax/minimax-m3",
    "z-ai/glm-5.2",
    "xiaomi/mimo-v2.5-pro",
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
)

SYNTH_FRONTIER_MODEL_ORDER = (
    "anthropic/claude-opus-4.8",
    "openai/gpt-5.5",
    "google/gemini-3.1-pro-preview",
    "google/gemini-3.5-flash",
    "minimax/minimax-m3",
    "z-ai/glm-5.2",
    "xiaomi/mimo-v2.5-pro",
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
)

SYNTH_CODE_BUDGET_1_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k2.7-code",
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
)

SYNTH_CODE_BUDGET_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k2.7-code",
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
)

SYNTH_CODE_QUALITY_1_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k2.7-code",
    "z-ai/glm-5.2",
    "google/gemma-4-31b-it",
    DEEPSEEK_V4_PRO_0423_MODEL_ID,
)

SYNTH_CODE_QUALITY_MODEL_ORDER = (
    "minimax/minimax-m3",
    "moonshotai/kimi-k2.7-code",
    "z-ai/glm-5.2",
    "google/gemma-4-31b-it",
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
)

# Models a trustedrouter/fusion request bills when the caller sends no panel
# overrides. The gateway (quill-cloud-proxy enclave fusion.go) runs the
# `quality` preset panel, judges with fusionDefaultJudgeModels and synthesizes
# with fusionDefaultFinalModels, and bills each inner call at the inner model's
# own price. These IDs are the ones the gateway authorizes, verbatim.
# Listed for catalog pricing only: Fusion executes inside the gateway, never
# through control-plane routing.
FUSION_BILLED_MODEL_ORDER = (
    # panel (fusionQualityPanel)
    "minimax/minimax-m3",
    "moonshotai/kimi-k2.6",
    "z-ai/glm-5.2",
    "google/gemma-4-31b-it",
    "deepseek/deepseek-v4-pro",
    # judge (fusionDefaultJudgeModels): kimi-k2.7-code, then minimax-m3
    "moonshotai/kimi-k2.7-code",
    # final (fusionDefaultFinalModels): glm-5.2, then minimax-m3, both above
)

# trustedrouter/fusion-code differs from fusion only by applyFusionCodeSwap:
# the general Kimi panel member becomes the code-tuned Kimi.
FUSION_CODE_BILLED_MODEL_ORDER = tuple(
    "moonshotai/kimi-k2.7-code" if model_id == "moonshotai/kimi-k2.6" else model_id
    for model_id in FUSION_BILLED_MODEL_ORDER
)

SYNTH_CODE_FRONTIER_MODEL_ORDER = (
    "anthropic/claude-opus-4.8",
    "openai/gpt-5.5",
    "anthropic/claude-sonnet-4.6",
    "google/gemini-3.1-pro-preview",
    "moonshotai/kimi-k2.7-code",
)

SOCRATES_WORKER_MODEL_ORDER = ("cerebras/gpt-oss-120b", "deepseek/deepseek-v4-flash")

SOCRATES_ADVISOR_MODEL_ORDER = (SOCRATES_PRO_1_0_MODEL_ID,)

SOCRATES_CATALOG_MODEL_ORDER = (
    "cerebras/gpt-oss-120b",
    "deepseek/deepseek-v4-flash",
    "cerebras/zai-glm-4.7",
    "xiaomi/mimo-v2.5-pro-ultraspeed",
    "anthropic/claude-opus-4.8",
)

SOCRATES_1_1_WORKER_MODEL_ORDER = (
    "xiaomi/mimo-v2.5-pro-ultraspeed",
    "minimax/minimax-m3",
    "z-ai/glm-5.3-fast",
    "deepseek/deepseek-v4-flash",
)

SOCRATES_1_1_CATALOG_MODEL_ORDER = (
    *SOCRATES_1_1_WORKER_MODEL_ORDER,
    ZEUS_1_0_MODEL_ID,
)

SOCRATES_2_0_WORKER_MODEL_ORDER = (
    "xiaomi/mimo-v2.5-pro-ultraspeed",
    "minimax/minimax-m3",
    "z-ai/glm-5.3-fast",
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
)

SOCRATES_2_0_CATALOG_MODEL_ORDER = (
    *SOCRATES_2_0_WORKER_MODEL_ORDER,
    ZEUS_2_0_MODEL_ID,
)

SOCRATES_3_0_WORKER_MODEL_ORDER = (
    "xiaomi/mimo-v2.6-pro-ultraspeed",
    MIMO_2_6_PRO_MODEL_ID,
    DEEPSEEK_V4_1_FLASH_MODEL_ID,
    "z-ai/glm-5.3",
)

SOCRATES_3_0_CATALOG_MODEL_ORDER = (*SOCRATES_3_0_WORKER_MODEL_ORDER, ZEUS_3_0_MODEL_ID)

PLATO_4_0_CATALOG_MODEL_ORDER = (
    MIMO_2_6_PRO_MODEL_ID,
    DEEPSEEK_V4_1_FLASH_MODEL_ID,
    "z-ai/glm-5.3",
    PROMETHEUS_4_0_MODEL_ID,
)

SELECTOR_CATALOG_MODEL_ORDER = (
    *SYNTH_QUALITY_MODEL_ORDER,
    "moonshotai/kimi-k2.7-code",
    "minimax/minimax-m3",
)

MAPREDUCE_CATALOG_MODEL_ORDER = (
    "deepseek/deepseek-v4-flash",
    "minimax/minimax-m3",
    "cerebras/gpt-oss-120b",
    *SYNTH_QUALITY_MODEL_ORDER,
)

ADVISOR_CATALOG_MODEL_ORDERS: dict[str, tuple[str, ...]] = {
    SOCRATES_1_0_MODEL_ID: SOCRATES_CATALOG_MODEL_ORDER,
    SOCRATES_1_1_MODEL_ID: SOCRATES_1_1_CATALOG_MODEL_ORDER,
    SOCRATES_2_0_MODEL_ID: SOCRATES_2_0_CATALOG_MODEL_ORDER,
    SOCRATES_3_0_MODEL_ID: SOCRATES_3_0_CATALOG_MODEL_ORDER,
    SOCRATES_MODEL_ID: SOCRATES_3_0_CATALOG_MODEL_ORDER,
    ADVISOR_MODEL_ID: SOCRATES_CATALOG_MODEL_ORDER,
    SUBAGENT_MODEL_ID: (
        "deepseek/deepseek-v4-flash",
        "cerebras/gpt-oss-120b",
        "anthropic/claude-sonnet-5",
    ),
    ARISTOTLE_1_0_MODEL_ID: (
        "deepseek/deepseek-v4-flash",
        *SYNTH_FRONTIER_1_MODEL_ORDER,
    ),
    ARISTOTLE_1_1_MODEL_ID: (
        "z-ai/glm-5.3-fast",
        "z-ai/glm-5.2",
        ZEUS_1_0_MODEL_ID,
    ),
    ARISTOTLE_MODEL_ID: (
        "z-ai/glm-5.3-fast",
        "z-ai/glm-5.2",
        ZEUS_2_0_MODEL_ID,
    ),
    ARISTOTLE_2_0_MODEL_ID: (
        "z-ai/glm-5.3-fast",
        "z-ai/glm-5.2",
        ZEUS_2_0_MODEL_ID,
    ),
    PLATO_1_0_MODEL_ID: (
        "deepseek/deepseek-v4-flash",
        "z-ai/glm-5.2",
        *SYNTH_PROMETHEUS_1_MODEL_ORDER,
    ),
    PLATO_MODEL_ID: PLATO_4_0_CATALOG_MODEL_ORDER,
    PLATO_4_0_MODEL_ID: PLATO_4_0_CATALOG_MODEL_ORDER,
    PLATO_3_0_MODEL_ID: (
        DEEPSEEK_V4_PRO_0813_MODEL_ID,
        PROMETHEUS_3_0_MODEL_ID,
    ),
    PLATO_PRO_1_0_MODEL_ID: (
        "z-ai/glm-5.2",
        PROMETHEUS_1_0_1M_MODEL_ID,
    ),
    PLATO_PRO_2_0_MODEL_ID: (
        "z-ai/glm-5.2",
        PROMETHEUS_2_0_MODEL_ID,
    ),
    PLATO_PRO_MODEL_ID: (
        "z-ai/glm-5.2",
        PROMETHEUS_2_0_MODEL_ID,
    ),
    SOCRATES_PRO_1_0_MODEL_ID: (
        "cerebras/zai-glm-4.7",
        "xiaomi/mimo-v2.5-pro-ultraspeed",
        "anthropic/claude-opus-4.8",
    ),
    SOCRATES_PRO_MODEL_ID: (
        "cerebras/zai-glm-4.7",
        "xiaomi/mimo-v2.5-pro-ultraspeed",
        "anthropic/claude-opus-4.8",
    ),
    SOCRATES_PRO_PLUS_1_0_MODEL_ID: SOCRATES_1_1_CATALOG_MODEL_ORDER,
    SOCRATES_PRO_PLUS_MODEL_ID: SOCRATES_1_1_CATALOG_MODEL_ORDER,
    OPEN_PATCHER_A1_MODEL_ID: (
        OPEN_PATCHER_S1_MODEL_ID,
        PROMETHEUS_1_0_MODEL_ID,
    ),
    OPEN_PATCHER_FAST1_MODEL_ID: (
        "z-ai/glm-5.3-fast",
        OPEN_PATCHER_A1_MODEL_ID,
    ),
    OPEN_PATCHER_G1_MODEL_ID: (
        "z-ai/glm-5.3-fast",
        "z-ai/glm-5.2",
        "moonshotai/kimi-k2.7-code",
        PROMETHEUS_1_0_1M_MODEL_ID,
    ),
    OPEN_PATCHER_G2_MODEL_ID: (
        "moonshotai/kimi-k3",
        "google/gemma-4-31b-it",
        PROMETHEUS_2_0_MODEL_ID,
    ),
    OPEN_PATCHER_G3_MODEL_ID: (
        "moonshotai/kimi-k3",
        "google/gemma-4-31b-it",
        PROMETHEUS_3_0_MODEL_ID,
    ),
    ATHENA_1_0_MODEL_ID: (
        "z-ai/glm-5.3-fast",
        "z-ai/glm-5.2",
        ZEUS_1_0_MINI_MODEL_ID,
        "moonshotai/kimi-k2.7-code",
        "moonshotai/kimi-k2.6",
    ),
    ATHENA_2_0_MODEL_ID: (
        "z-ai/glm-5.3-fast",
        "z-ai/glm-5.2",
        ZEUS_2_0_MODEL_ID,
        "moonshotai/kimi-k2.7-code",
        "moonshotai/kimi-k2.6",
    ),
    ATHENA_MODEL_ID: (
        "z-ai/glm-5.3-fast",
        "z-ai/glm-5.2",
        ZEUS_2_0_MODEL_ID,
        "moonshotai/kimi-k2.7-code",
        "moonshotai/kimi-k2.6",
    ),
    LIBERTY_2_0_MODEL_ID: (
        "nvidia/nemotron-3-ultra-550b-a55b",
        LIBERTY_1_0_1M_MODEL_ID,
        LIBERTY_1_0_MODEL_ID,
    ),
    PARASAIL_LIBERTY_2_0_MODEL_ID: (
        "nvidia/nemotron-3-ultra-550b-a55b",
        LIBERTY_1_0_1M_MODEL_ID,
        LIBERTY_1_0_MODEL_ID,
    ),
    LIBERTY_3_0_MODEL_ID: (
        "nvidia/nemotron-3-ultra-550b-a55b",
        "google/gemma-4-31b-it",
        "openai/gpt-oss-120b",
        LIBERTY_1_0_1M_MODEL_ID,
        "thinkingmachines/inkling",
    ),
}


class _DecisionFallbackRoute(TypedDict):
    provider: str
    upstream_id: str
    cost_dollars_per_million: str


class _DecisionSpec(TypedDict):
    id: str
    name: str
    provider: str
    upstream_id: str
    context_length: int
    cost_dollars_per_million: str
    fallback_routes: tuple[_DecisionFallbackRoute, ...]


# Hosted decision models. Input-only pricing; the provider does not meter
# output. Native decision models (an ordinary chat model driven with strict
# structured output) are NOT listed here -- they keep their chat catalog entry
# and are named in NATIVE_DECISION_MODEL_IDS below.
#
# `provider` is the vendor's own API and is tried first (routing.py prefers it
# by default). `fallback_routes` are other hosts for the SAME model, each with
# its own upstream id and its own price, that the gateway fails over to when
# the vendor is down or rate limiting. Each host speaks its own wire format;
# the gateway translates every one of them to the public /v1/decide shape.
_DECISION_SPECS: tuple[_DecisionSpec, ...] = (
    {
        "id": "microsoft/microsoft-decision-1",
        "name": "Microsoft Decision-1",
        "provider": "azure",
        "upstream_id": "tr-decision-1",
        "context_length": 32768,
        "cost_dollars_per_million": "0.042",
        "fallback_routes": (),
    },
    {
        "id": "typesafe-ai/jev",
        "name": "TypeSafe AI Jev",
        "provider": "typesafe",
        "upstream_id": "jev-latest",
        # TypeSafe budgets 32k tokens for `state` plus the longest question.
        "context_length": 32000,
        "cost_dollars_per_million": "0.042",
        # Vendor only. A Vercel AI Gateway relay was wired as the failover from
        # 2026-09-21 to 2026-10-22 and served three requests, all a launch test;
        # it sent `state` through a second third party for no measured benefit.
        "fallback_routes": (),
    },
)

# Chat models the attested gateway drives as decision models on POST
# /v1/decide. The prompt carries the exact output skeleton, a strict json_schema
# is added where the host can enforce one, reasoning is off unless the caller
# asks for it, and whatever comes back is coerced into form and then put
# through the same strict verification pass as a hosted model's answer. The
# gateway holds its own copy of this list; tests on both sides pin it.
NATIVE_DECISION_MODEL_IDS: tuple[str, ...] = (
    *(named.id for named in NAMED_DECISION_MODELS),
    # The chat models behind the names stay callable under their own ids, tuned
    # the same way: a name is a convenience, not a gate.
    "inception/mercury-3",
    "z-ai/glm-5.3-fast",
    "meta-llama/llama-3.3-70b-instruct",
    "google/gemini-3.1-flash-lite",
    "openai/gpt-oss-20b",
    "google/gemma-4-26b-a4b-it",
    "deepseek/deepseek-v4.1-flash",
)

# The host the gateway prefers for each tuned native decision model (for the
# named model, the head of its chain). Tuned entries were chosen from a paid
# live eval, not a capability table: e.g. Gemma 4 26B A4B is driven by prompt
# alone, and scores 29/29 that way on each host in its chain. ANY
# other chat model also works on /v1/decide, untuned; these are the ones
# TrustedRouter has measured and stands behind. Every pinned host must offer a
# CREDITS route: openai/gpt-5.4-nano was measured too and left out because its
# only OpenAI route is bring-your-own-key, so most customers could not call it.
NATIVE_DECISION_MODEL_PROVIDERS: dict[str, str] = {
    **{named.id: named.chain[0] for named in NAMED_DECISION_MODELS},
    "inception/mercury-3": "inception",
    "z-ai/glm-5.3-fast": "fireworks",
    "meta-llama/llama-3.3-70b-instruct": "wandb",
    "google/gemini-3.1-flash-lite": "google-ai-studio",
    "openai/gpt-oss-20b": "deepinfra",
    "google/gemma-4-26b-a4b-it": "nextbit",
    "deepseek/deepseek-v4.1-flash": "wafer",
}


class _EmbeddingSpec(TypedDict):
    id: str
    name: str
    provider: str
    upstream_id: str
    context_length: int
    cost_dollars_per_million: str


_EMBEDDING_SPECS: tuple[_EmbeddingSpec, ...] = (
    # DeepInfra /models/list quotes cents per input token; rates here are USD/M.
    # Keep native case for dispatch and publish a case-stable catalog ID.
    *(
        _EmbeddingSpec(
            id=native.lower(), name=native.split("/", 1)[1], provider="deepinfra",
            upstream_id=native, context_length=context, cost_dollars_per_million=rate,
        )
        for native, context, rate in (
            ("BAAI/bge-base-en-v1.5", 512, "0.005"),
            ("BAAI/bge-en-icl", 8192, "0.01"),
            ("BAAI/bge-large-en-v1.5", 512, "0.01"),
            ("BAAI/bge-m3", 8192, "0.01"),
            ("intfloat/e5-base-v2", 512, "0.005"),
            ("intfloat/e5-large-v2", 512, "0.01"),
            ("intfloat/multilingual-e5-large", 512, "0.01"),
            ("nvidia/Nemotron-3-Embed-1B-BF16", 32768, "0.015"),
            ("nvidia/Nemotron-3-Embed-8B", 32768, "0.035"),
            ("Qwen/Qwen3-Embedding-0.6B", 32768, "0.01"),
            ("sentence-transformers/all-MiniLM-L6-v2", 512, "0.005"),
            ("sentence-transformers/all-MiniLM-L12-v2", 512, "0.005"),
            ("sentence-transformers/all-mpnet-base-v2", 512, "0.005"),
            ("sentence-transformers/multi-qa-mpnet-base-dot-v1", 512, "0.005"),
            ("sentence-transformers/paraphrase-MiniLM-L6-v2", 512, "0.005"),
            ("shibing624/text2vec-base-chinese", 512, "0.005"),
            ("thenlper/gte-base", 512, "0.005"),
            ("thenlper/gte-large", 512, "0.01"),
        )
    ),
    # OpenAI — api.openai.com/v1/embeddings (OpenAI-shaped)
    {
        "id": "openai/text-embedding-3-large",
        "name": "OpenAI Text Embedding 3 Large",
        "provider": "openai",
        "upstream_id": "text-embedding-3-large",
        "context_length": 8191,
        "cost_dollars_per_million": "0.13",
    },
    {
        "id": "openai/text-embedding-3-small",
        "name": "OpenAI Text Embedding 3 Small",
        "provider": "openai",
        "upstream_id": "text-embedding-3-small",
        "context_length": 8191,
        "cost_dollars_per_million": "0.02",
    },
    {
        "id": "openai/text-embedding-ada-002",
        "name": "OpenAI Text Embedding Ada 002",
        "provider": "openai",
        "upstream_id": "text-embedding-ada-002",
        "context_length": 8191,
        "cost_dollars_per_million": "0.10",
    },
    # Google Gemini — generativelanguage.googleapis.com/v1beta :embedContent
    {
        "id": "google/gemini-embedding-001",
        "name": "Gemini Embedding 001",
        "provider": "google-ai-studio",
        "upstream_id": "gemini-embedding-001",
        "context_length": 2048,
        "cost_dollars_per_million": "0.15",
    },
    # Together — api.together.xyz/v1/embeddings (OpenAI-shaped). Only the
    # SERVERLESS embedding model is carried: verified live against Together
    # on our account 2026-06-07. (m2-bert + bge-large-en are retired;
    # BAAI/bge-base-en-v1.5 is listed in /v1/models but is dedicated-only —
    # the serverless endpoint 400s it "create a dedicated endpoint" — so it's
    # intentionally excluded. multilingual-e5-large-instruct returns 200.)
    {
        "id": "intfloat/multilingual-e5-large-instruct",
        "name": "Multilingual E5 Large Instruct",
        "provider": "together",
        "upstream_id": "intfloat/multilingual-e5-large-instruct",
        "context_length": 512,
        "cost_dollars_per_million": "0.02",
    },
    # Cohere — api.cohere.com/v2/embed (NATIVE shape; enclave adapts to OpenAI)
    {
        "id": "cohere/embed-v4.0",
        "name": "Cohere Embed v4.0",
        "provider": "cohere",
        "upstream_id": "embed-v4.0",
        "context_length": 128_000,
        "cost_dollars_per_million": "0.12",
    },
    {
        "id": "cohere/embed-english-v3.0",
        "name": "Cohere Embed English v3.0",
        "provider": "cohere",
        "upstream_id": "embed-english-v3.0",
        "context_length": 512,
        "cost_dollars_per_million": "0.10",
    },
    {
        "id": "cohere/embed-multilingual-v3.0",
        "name": "Cohere Embed Multilingual v3.0",
        "provider": "cohere",
        "upstream_id": "embed-multilingual-v3.0",
        "context_length": 512,
        "cost_dollars_per_million": "0.10",
    },
    # Voyage AI — api.voyageai.com/v1/embeddings (OpenAI-shaped). voyage-3-large
    # is top-tier retrieval-per-dollar; supports MRL output dims + int8/binary
    # quantization (callers pass `dimensions` / `output_dtype`).
    {
        "id": "voyage/voyage-3-large",
        "name": "Voyage 3 Large",
        "provider": "voyage",
        "upstream_id": "voyage-3-large",
        "context_length": 32_000,
        "cost_dollars_per_million": "0.18",
    },
    # Qwen3-Embedding-8B — open model, served serverlessly by DeepInfra
    # (api.deepinfra.com/v1/openai/embeddings, OpenAI-shaped). Tops MTEB; 4096
    # dims with MRL. Routed via DeepInfra so TR runs no GPU. (Verify the route
    # is live on our DeepInfra key via the daily embeddings probe.)
    {
        "id": "Qwen/Qwen3-Embedding-8B",
        "name": "Qwen3 Embedding 8B",
        "provider": "deepinfra",
        "upstream_id": "Qwen/Qwen3-Embedding-8B",
        "context_length": 32_000,
        "cost_dollars_per_million": "0.01",
    },
)

_PROVIDER_SERVED_MODEL_ALLOWLIST: dict[str, frozenset[str]] = {
    # GMI's /models listing has historically included models that were not
    # callable on our account. Route Credits traffic only to the verified set;
    # BYOK stays visible because customer entitlements may differ. A new GMI
    # model earns its way in through a paid exact-content canary.
    "gmi": frozenset(
        {
            "deepseek/deepseek-v4-pro",
            "minimax/minimax-m3.1-flash",
            "moonshotai/kimi-k3",
            "tencent/hy4-preview",
            "z-ai/glm-5",
            "z-ai/glm-5.1",
            "z-ai/glm-5.2",
            "z-ai/glm-5.4",
        }
    ),
}

_UNSERVED_CREDITS_MODELS: frozenset[str] = frozenset(
    {
        "openai/gpt-5.4",
        "openai/gpt-5.4-nano",
        "openai/gpt-5.4-pro",
        "openai/gpt-5.5-pro",
    }
)

_PROVIDER_UNSERVED_CREDITS_MODELS: dict[str, frozenset[str]] = {
    "anthropic": frozenset(
        {
            # Undated alias stopped serving on TR's operator key ~2026-06-21.
            # Credits-only drop keeps BYOK visible for customers whose own keys
            # may still serve it; PROMOTE to _PROVIDER_DEPRECATED_UPSTREAM_MODELS
            # after Anthropic's formal retirement on 2026-08-05.
            "anthropic/claude-opus-4.1",
        }
    ),
    "gmi": frozenset(
        {
            "anthropic/claude-opus-4.7",
            "openai/gpt-5.5",
            # 2026-07-15: the snapshot route returns 404 when pinned to GMI.
            # Keep the directly verified Baseten route.
            "nvidia/nemotron-3-ultra-550b-a55b",
            # 2026-06-24: GMI returns HTTP 200 with an empty assistant message
            # for these Gemma 4 routes when pinned through the live gateway.
            # Treat as unserved for prepaid routing until GMI returns usable
            # text; leave customer BYOK routes visible.
            "google/gemma-4-26b-a4b-it",
            "google/gemma-4-31b-it",
        }
    ),
    "deepseek": frozenset({"deepseek/deepseek-chat-v3.1", "deepseek/deepseek-v3.2"}),
    "nebius": frozenset({"google/gemma-2-2b-it", "meta-llama/Meta-Llama-3.1-8B-Instruct"}),
    "zai": frozenset({"z-ai/glm-4-32b", "z-ai/glm-4.7-flash"}),
    "grok": frozenset({"x-ai/grok-4.20-multi-agent"}),
    # parasail — listed in the upstream snapshot, but Parasail's own chat API
    # returns 403 "deployment ... doesn't exist or isn't accessible" for these
    # routes on our operator key (direct API probe 2026-06-05). Keep BYOK
    # visible for customer accounts, but do not route prepaid traffic here.
    "parasail": frozenset(
        {
            "qwen/qwen3-235b-a22b-2507",
            "z-ai/glm-5",
            # 2026-06-24: live gateway probes pinned to Parasail return
            # deterministic provider 403 "Forbidden" HTML for these routes
            # on the operator key. These are config/unserved, not downtime.
            "deepseek/deepseek-v3.2",
            "moonshotai/kimi-k2.5",
            "stepfun/step-3.5-flash",
            "z-ai/glm-4.7",
        }
    ),
    # novita — Novita's /models currently lists these ids, but chat returns
    # MODEL_NOT_AVAILABLE / SERVICE_NOT_AVAILABLE for the exact routes below
    # on our operator key (direct API probes 2026-06-05/06). Other Novita
    # failures observed the same hour were overload/timeouts (ttfb_exceeded),
    # so THOSE stay counted as provider health and are NOT dropped here — they
    # work when Novita isn't overloaded. Second batch (2026-06-06) added after a
    # verified sweep cross-checked each failing route's error class.
    "novita": frozenset(
        {
            "meta-llama/llama-3-8b-instruct",
            "qwen/qwen2.5-vl-72b-instruct",
            "qwen/qwen3-4b-fp8",
            # 2026-06-06: persistent MODEL_NOT_AVAILABLE / SERVICE_NOT_AVAILABLE
            "baidu/ernie-4.5-21B-a3b-thinking",
            "baidu/ernie-4.5-300b-a47b-paddle",
            "baidu/ernie-4.5-vl-28b-a3b-thinking",
            "deepseek/deepseek-r1-0528-qwen3-8b",
            "nousresearch/hermes-2-pro-llama-3-8b",
            "qwen/qwen2.5-7b-instruct",
            "qwen/qwen3-30b-a3b-fp8",
            "qwen/qwen3-32b-fp8",
            # 2026-06-24: explicit MODEL_NOT_AVAILABLE from Novita.
            "deepseek/deepseek-prover-v2-671b",
            # 2026-06-06 batch 3: dropped after a SERIALIZED re-test (cooldown +
            # 25s gaps, so not our own rate-limit). sao10k/xiaomimimo return a
            # fast explicit NOT_AVAILABLE; the rest queue with no first byte then
            # 429 (~60s) — i.e. Novita never usefully serves them on our key, so
            # they only 502 + burn the SLO. (NB: nebius Qwen3.5-397B-A17B-fast,
            # also slow, is deliberately KEPT — a 397B model legitimately takes
            # >20s to first token and we want it available.)
            "qwen/qwen3-8b-fp8",
            "meta-llama/llama-3.2-3b-instruct",
            "gryphe/mythomax-l2-13b",
            "paddlepaddle/paddleocr-vl",
            "sao10k/l3-70b-euryale-v2.1",
            "xiaomimimo/mimo-v2-flash",
        }
    ),
    # minimax — first-party MiniMax-M2.1 and MiniMax-M2.5 return a 200 stream
    # containing only finish_reason=stop and no content on our operator key
    # (verified via pinned gateway probes 2026-06-05). Highspeed variants,
    # M2, M2.7, and M3 stream content correctly, so only suppress these two
    # Credits routes. BYOK remains available because customer accounts can
    # have different model behavior/entitlements.
    "minimax": frozenset({"minimax/minimax-m2.1", "minimax/minimax-m2.5"}),
    "google-ai-studio": frozenset(
        {
            "google/gemma-3-4b-it",
            "google/gemma-3-12b-it",
            "google/gemma-3-27b-it",
            "google/gemma-4-26b-a4b-it",
            "google/gemma-4-31b-it",
        }
    ),
    "google-vertex": frozenset(
        {
            "google/gemma-3-4b-it",
            "google/gemma-3-12b-it",
            "google/gemma-3-27b-it",
            "google/gemma-4-26b-a4b-it",
            "google/gemma-4-31b-it",
        }
    ),
}

_PROVIDER_DISPLAY_ORDER = ("tinfoil", "near-ai", "amazon-bedrock", "google-vertex")


# Legacy compatibility aliases (advisor/synth primitives) — completes
# ORCHESTRATION_PRIMITIVE_BY_MODEL_ID within this module so a direct import
# sees the full mapping, not just the base entries (codex #101).
for _advisor_model_id in (
    SOCRATES_1_0_MODEL_ID,
    SOCRATES_1_1_MODEL_ID,
    SOCRATES_2_0_MODEL_ID,
    SOCRATES_3_0_MODEL_ID,
    SOCRATES_MODEL_ID,
    ARISTOTLE_1_0_MODEL_ID,
    ARISTOTLE_1_1_MODEL_ID,
    ARISTOTLE_2_0_MODEL_ID,
    ARISTOTLE_MODEL_ID,
    PLATO_1_0_MODEL_ID,
    PLATO_3_0_MODEL_ID,
    PLATO_4_0_MODEL_ID,
    PLATO_MODEL_ID,
    PLATO_PRO_1_0_MODEL_ID,
    PLATO_PRO_2_0_MODEL_ID,
    PLATO_PRO_MODEL_ID,
    SOCRATES_PRO_1_0_MODEL_ID,
    SOCRATES_PRO_MODEL_ID,
    SOCRATES_PRO_PLUS_1_0_MODEL_ID,
    SOCRATES_PRO_PLUS_MODEL_ID,
    OPEN_PATCHER_A1_MODEL_ID,
    OPEN_PATCHER_FAST1_MODEL_ID,
    OPEN_PATCHER_G1_MODEL_ID,
    OPEN_PATCHER_G2_MODEL_ID,
    OPEN_PATCHER_G3_MODEL_ID,
    ATHENA_1_0_MODEL_ID,
    ATHENA_2_0_MODEL_ID,
    ATHENA_MODEL_ID,
    LIBERTY_2_0_MODEL_ID,
    PARASAIL_LIBERTY_2_0_MODEL_ID,
    LIBERTY_3_0_MODEL_ID,
):
    ORCHESTRATION_PRIMITIVE_BY_MODEL_ID[_advisor_model_id] = "advisor"

for _synth_model_id in (
    IRIS_MODEL_ID,
    PROMETHEUS_MODEL_ID,
    ZEUS_MODEL_ID,
    IRIS_1_0_MODEL_ID,
    IRIS_2_0_MODEL_ID,
    IRIS_3_0_MODEL_ID,
    PROMETHEUS_1_0_MODEL_ID,
    PROMETHEUS_1_0_1M_MODEL_ID,
    PROMETHEUS_2_0_MODEL_ID,
    PROMETHEUS_3_0_MODEL_ID,
    PROMETHEUS_4_0_MODEL_ID,
    ZEUS_1_0_MODEL_ID,
    ZEUS_1_0_MINI_MODEL_ID,
    ZEUS_2_0_MODEL_ID,
    ZEUS_3_0_MODEL_ID,
    IRIS_CODE_MODEL_ID,
    PROMETHEUS_CODE_MODEL_ID,
    ZEUS_CODE_MODEL_ID,
    IRIS_CODE_1_0_MODEL_ID,
    PROMETHEUS_CODE_1_0_MODEL_ID,
    ZEUS_CODE_1_0_MODEL_ID,
    OPEN_PATCHER_S1_MODEL_ID,
    OPEN_PATCHER_S2_MODEL_ID,
    OPEN_PATCHER_S3_MODEL_ID,
    LIBERTY_1_0_MODEL_ID,
    LIBERTY_1_0_1M_MODEL_ID,
    LIBERTY_4_0_MODEL_ID,
    LIBERTY_4_1_MODEL_ID,
):
    ORCHESTRATION_PRIMITIVE_BY_MODEL_ID[_synth_model_id] = "synth"


# ---------------------------------------------------------------------------
# MODEL ORIGIN (creator lab) METADATA
# ---------------------------------------------------------------------------
# Where a model was BUILT, keyed by the vendor prefix of its TrustedRouter model
# id (the part before the slash). This answers a different question from
# Provider.provider_headquarters_country above, which records where the operator
# of the routed API endpoint is legally based. A request for GLM through
# api.z.ai reaches a Singapore operator running weights from a Beijing lab, and
# both rows are needed to describe that honestly.
#
# Rules this table follows:
#   * One row per vendor prefix that actually appears in the catalog. Each cites
#     the lab's own page, its licence, or a regulatory filing where one states a
#     location, and a named reference work where the lab publishes none.
#   * country is an ISO 3166-1 alpha-2 code for the creator's home, or None when
#     the prefix has no single creator country. A None row must carry a note
#     saying why, and no row may claim a country without a source_url.
#   * Case variants are separate keys, because provider feeds publish upstream
#     ids verbatim (Qwen and qwen, MiniMaxAI and minimax) and the catalog keeps
#     them that way.
#   * Some prefixes are a serving namespace rather than a lab: lightning-ai and
#     cerebras publish other labs' weights under their own name. Those rows are
#     recorded with country None so nobody reads a hosting brand as an origin.
#   * A model's origin country is not a claim about that model's licence, export
#     status, or the jurisdiction any given request runs in.


@dataclass(frozen=True)
class ModelOrigin:
    country: str | None
    lab_name: str
    source_url: str | None = None
    note: str = ""


_MODEL_ORIGIN_US_NOUS_RESEARCH = ModelOrigin(
    country=PROVIDER_JURISDICTION_US,
    lab_name="Nous Research",
    source_url="https://portal.nousresearch.com/terms",
    note=(
        "Nous Research publishes the Hermes family (https://nousresearch.com/releases). "
        "Its terms identify Nous Research, Inc. as a Delaware corporation. "
        "This identifies the lab, not where training or inference runs."
    ),
)

_MODEL_ORIGIN_US_TRUSTEDROUTER = ModelOrigin(
    country=PROVIDER_JURISDICTION_US,
    lab_name="TrustedRouter",
    source_url="https://trustedrouter.com/",
    note=(
        "First-party record: the Liberty, Athena, OpenPatcher, and orchestration "
        "families are built by TrustedRouter, a US company. The OpenPatcher, "
        "Athena and Liberty 4.x ids in US_PROVIDER_ONLY_MODEL_IDS additionally force US-operated "
        "provider routes at request time."
    ),
)

_MODEL_ORIGIN_CN_ALIBABA = ModelOrigin(
    country=PROVIDER_JURISDICTION_CN,
    lab_name="Alibaba (Qwen)",
    source_url="https://www.alibabacloud.com/en/solutions/generative-ai/qwen",
    note=(
        "Alibaba Cloud states it provides the Qwen model series to the "
        "open-source community; Alibaba Group Holding Limited gives its "
        "principal executive offices as Hangzhou, China "
        "(https://www.alibabagroup.com/en-US/faqs-corporate-information)."
    ),
)

_MODEL_ORIGIN_CN_DEEPSEEK = ModelOrigin(
    country=PROVIDER_JURISDICTION_CN,
    lab_name="DeepSeek",
    source_url="https://cdn.deepseek.com/policies/en-US/deepseek-privacy-policy.html",
    note=(
        "DeepSeek's privacy policy names Hangzhou DeepSeek Artificial "
        "Intelligence Co., Ltd., registered in China, as data controller."
    ),
)

_MODEL_ORIGIN_CN_ZHIPU = ModelOrigin(
    country=PROVIDER_JURISDICTION_CN,
    lab_name="Z.ai (GLM)",
    source_url="https://en.wikipedia.org/wiki/Zhipu_AI",
    note=(
        "The GLM family comes from the Beijing-headquartered lab that renamed "
        "itself Z.ai in 2025, formerly Beijing Zhipu Huazhang Technology Co., "
        "Ltd. The API TrustedRouter routes to is operated by a Singapore entity "
        "(see the zai provider row), which is a separate fact."
    ),
)

_MODEL_ORIGIN_CN_MINIMAX = ModelOrigin(
    country=PROVIDER_JURISDICTION_CN,
    lab_name="MiniMax",
    source_url="https://en.wikipedia.org/wiki/MiniMax_Group",
    note="MiniMax Group Inc. is based in Shanghai, China and listed in Hong Kong (SEHK: 100).",
)

_MODEL_ORIGIN_CN_XIAOMI = ModelOrigin(
    country=PROVIDER_JURISDICTION_CN,
    lab_name="Xiaomi (MiMo)",
    source_url=(
        "https://ir.mi.com/system/files-encrypted/nasdaq_kms/assets/2026/04/28/"
        "5-29-08/Xiaomi%202025%20AR_EN.pdf"
    ),
    note=(
        "Xiaomi Corporation's 2025 annual report gives its head office and "
        "principal place of business as Xiaomi Campus, Haidian District, "
        "Beijing, PRC, with a Cayman Islands registered office."
    ),
)

_MODEL_ORIGIN_CN_STEPFUN = ModelOrigin(
    country=PROVIDER_JURISDICTION_CN,
    lab_name="StepFun",
    source_url="https://www.stepfun.com/legal/terms",
    note=(
        "StepFun's terms name Shanghai StepFun Intelligent Technology Co., "
        "Ltd. as the company providing its models and services."
    ),
)

_MODEL_ORIGIN_INDEPENDENT_SAO10K = ModelOrigin(
    country=None,
    lab_name="Sao10K (independent model author)",
    source_url="https://huggingface.co/Sao10K",
    note=(
        "These are community fine-tunes published by a pseudonymous individual. "
        "The author's profile discloses no company, legal entity, or country, so "
        "no origin country is recorded rather than inferred from a handle."
    ),
)

MODEL_ORIGINS: dict[str, ModelOrigin] = {
    "aisingapore": ModelOrigin(
        country="SG",
        lab_name="AI Singapore",
        source_url="https://aisingapore.org/",
        note="AI Singapore lists SEA-LION as a project of its national AI programme.",
    ),
    "swiss-ai": ModelOrigin(
        country="CH",
        lab_name="Swiss AI Initiative",
        source_url="https://www.swiss-ai.org/swiss-ai-projects",
        note="The initiative credits ETH Zurich and EPFL for the Apertus model project.",
    ),
    "fal": ModelOrigin(
        country=None,
        lab_name="fal (hosted variants)",
        source_url="https://fal.ai/models/fal-ai/flux-2/flash",
        note=(
            "The fal namespace includes hosted variants of other labs' weights, "
            "including Black Forest Labs' FLUX. The serving prefix alone "
            "does not establish one development country for all variants."
        ),
    ),
    "cloudflare": ModelOrigin(
        country=None,
        lab_name="Cloudflare",
        source_url="https://blog.cloudflare.com/clef-decision-models/",
        note=(
            "Cloudflare describes its development of Clef, but does not identify a single "
            "country for the research team. Serving region is not model origin."
        ),
    ),
    "fireworks": ModelOrigin(
        country=None,
        lab_name="Fireworks AI",
        source_url="https://fireworks.ai/models/fireworks/rune",
        note=(
            "Fireworks publishes the Rune decision model but does not establish a single "
            "development country. Hosted third-party weights keep their own origin."
        ),
    ),
    "ideogram": ModelOrigin(
        country=PROVIDER_JURISDICTION_CA,
        lab_name="Ideogram",
        source_url="https://ideogram.ai/features/about/",
        note="Ideogram identifies Toronto as its headquarters and lists its Ideogram 4.0 release.",
    ),
    "krea": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Krea",
        source_url="https://www.krea.ai/business-terms",
        note="KREA.AI, INC. gives its business address in San Francisco, California.",
    ),
    "bytedance-seed": ModelOrigin(
        country=PROVIDER_JURISDICTION_CN,
        lab_name="ByteDance Seed",
        source_url="https://www.bytedance.com/about?locale=en",
        note="ByteDance was founded in Beijing. Model origin is distinct from BytePlus serving location.",
    ),
    "baai": ModelOrigin(
        country="CN", lab_name="Beijing Academy of Artificial Intelligence",
        source_url="https://huggingface.co/BAAI/bge-m3",
        note="Model developer, not the location of the serving endpoint.",
    ),
    "fish-audio": ModelOrigin(
        country=None,
        lab_name="Fish Audio",
        source_url="https://fish.audio/blog/fish-audio-52m-seed-funding/",
        note=(
            "Fish Audio identifies its research team but not a single development country. "
            "Hanabi AI Inc.'s Delaware registration does not establish where the models were built."
        ),
    ),
    "intfloat": ModelOrigin(
        country=None, lab_name="E5 authors (intfloat)",
        source_url="https://huggingface.co/intfloat/e5-large-v2",
        note="The model card identifies the authors, not a single developer jurisdiction.",
    ),
    "sentence-transformers": ModelOrigin(
        country=None, lab_name="Sentence Transformers contributors",
        source_url="https://www.sbert.net/docs/publications.html",
        note="This community namespace covers multiple collaborations, not a single legal entity.",
    ),
    "tokyotech-llm": ModelOrigin(
        country="JP",
        lab_name="Swallow (Institute of Science Tokyo and AIST)",
        source_url="https://swallow-llm.github.io/index.en.html",
        note="The Swallow project identifies its Japanese research institutions and development in Japan.",
    ),
    # --- United States ---
    "trustedrouter": _MODEL_ORIGIN_US_TRUSTEDROUTER,
    "allenai": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Allen Institute for AI (Ai2)",
        source_url="https://allenai.org/about",
        note="Ai2, the developer of the Tulu family, identifies itself as a Seattle-based research institute.",
    ),
    "arcee-ai": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Arcee AI",
        source_url="https://www.arcee.ai/about",
        note="Arcee identifies itself as a US model lab and describes training models in San Francisco.",
    ),
    "voyage": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Voyage AI",
        source_url="https://www.voyageai.com/privacy",
        note=(
            "Voyage AI Innovations, Inc. owns and operates the service. Its February 20, 2025 "
            "privacy policy says information from users outside the United States may be "
            "transferred to and processed in the United States."
        ),
    ),
    "reflection": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Reflection AI",
        source_url="https://reflection.ai/legal/privacy-policy",
        note=(
            "Reflection AI, Inc.'s August 28, 2026 privacy policy lists its "
            "contact address in New York. Its first-party Beam announcement "
            "(https://reflection.ai/blog/introducing-beam) identifies the lab "
            "as the model's developer. This describes the developer, not inference residency."
        ),
    ),
    "inception": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Inception Labs",
        source_url="https://www.inceptionlabs.ai/docs/terms-of-use",
        note=(
            "Inception AI, Inc.'s terms list its address in Redwood City, California. "
            "This describes the model developer, not inference residency."
        ),
    ),
    "subquadratic": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Subquadratic",
        source_url="https://docs.subq.ai/using-the-api/models/",
        note=(
            "Subquadratic develops the SubQ Savant and SubQ Snap models in the United States. "
            "This describes the model developer, not inference residency."
        ),
    ),
    "elevenlabs": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="ElevenLabs",
        source_url="https://elevenlabs.io/contact-legal",
        note="Eleven Labs Inc. lists its legal address in New York; this is not an inference-residency claim.",
    ),
    "liquid": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Liquid AI",
        source_url=(
            "https://www.liquid.ai/press/"
            "g42-and-liquid-ai-partner-to-deliver-private-local-and-efficient-ai-solutions-to-enterprises-at-scale"
        ),
        note="Liquid AI identifies its headquarters as Cambridge, Massachusetts. This is not a serving location.",
    ),
    "openai": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="OpenAI",
        source_url="https://openai.com/policies/row-terms-of-use/",
        note=(
            "OpenAI's terms of use name OpenAI OpCo, LLC, a Delaware company at "
            "1455 3rd Street, San Francisco, CA 94158."
        ),
    ),
    "anthropic": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Anthropic",
        source_url="https://www.anthropic.com/legal/commercial-terms",
        note=(
            "Anthropic's commercial terms contract through Anthropic, PBC under "
            "California law outside the EEA, Switzerland, and the UK, where "
            "Anthropic Ireland, Limited applies instead."
        ),
    ),
    "google": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Google DeepMind",
        source_url="https://s206.q4cdn.com/479360582/files/doc_financials/2025/q4/GOOG-10-K-2025.pdf",
        note=(
            "Gemini and Gemma come from Google DeepMind, part of Alphabet Inc., "
            "whose 10-K gives principal executive offices at 1600 Amphitheatre "
            "Parkway, Mountain View, California. The code records that parent's "
            "home, not the location of every team that worked on a model."
        ),
    ),
    "meta": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Meta",
        source_url="https://www.sec.gov/Archives/edgar/data/1326801/000162828026003942/meta-20251231.htm",
        note=(
            "Meta Platforms, Inc.'s 2025 Form 10-K gives principal executive "
            "offices in Menlo Park, California. This records the model maker's "
            "home, not an inference serving region or a data-retention guarantee."
        ),
    ),
    "meta-models": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Meta",
        source_url="https://www.sec.gov/Archives/edgar/data/1326801/000162828026003942/meta-20251231.htm",
        note=(
            "Meta's verified publisher at https://huggingface.co/meta-models "
            "publishes Muse weights. The country records Meta Platforms' "
            "principal executive offices, not an inference serving region "
            "or a data-retention guarantee."
        ),
    ),
    "meta-llama": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Meta",
        source_url="https://developer.meta.com/ai/llama4/license/",
        note=(
            "The Llama licence names Meta Platforms, Inc. for licensees outside "
            "the EEA and Switzerland, and Meta Platforms Ireland Limited within "
            "them."
        ),
    ),
    "nace-ai": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Nace.AI",
        source_url="https://www.nace.ai/about",
        note="Nace.AI identifies itself as the developer of Drex and lists Palo Alto, California as its headquarters.",
    ),
    "nousresearch": _MODEL_ORIGIN_US_NOUS_RESEARCH,
    "NousResearch": _MODEL_ORIGIN_US_NOUS_RESEARCH,
    "nvidia": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="NVIDIA",
        source_url="https://investor.nvidia.com/governance/contact-the-board/default.aspx",
        note=(
            "The Nemotron family comes from NVIDIA Corporation, whose corporate "
            "address for stockholder communications is 2788 San Tomas "
            "Expressway, Santa Clara, California 95051."
        ),
    ),
    "x-ai": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="xAI",
        source_url="https://x.ai/legal/terms-of-service",
        note=(
            "xAI's consumer terms take legal notices at 1450 Page Mill Rd., Palo "
            "Alto, CA 94304 and are governed by the laws of the State of Texas."
        ),
    ),
    "thinkingmachines": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Thinking Machines Lab",
        source_url="https://en.wikipedia.org/wiki/Thinking_Machines_Lab",
        note=(
            "Thinking Machines Lab Inc. is a public benefit corporation based in "
            "San Francisco, California. Its own site names the company without "
            "stating a location."
        ),
    ),
    "midjourney": ModelOrigin(
        country=None,
        lab_name="Midjourney",
        source_url="https://docs.midjourney.com/hc/en-us/articles/32199405667853-Version",
        note=(
            "Midjourney publishes the V series and develops Niji with Spellbrush. "
            "Its version guide does not identify a single development country. "
            "Distribution via Youchuan or Atlas Cloud does not establish model origin."
        ),
    ),
    "microsoft": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Microsoft Research",
        source_url="https://www.microsoft.com/en-us/privacy/privacystatement",
        note=(
            "The Phi family is built by Microsoft Research. Microsoft's privacy "
            "statement identifies Microsoft Corporation at One Microsoft Way, "
            "Redmond, Washington 98052, United States."
        ),
    ),
    "recraft": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="Recraft",
        source_url="https://www.recraft.ai/legal/terms",
        note=(
            "Recraft's terms name Recraft Inc. and give its notices address as "
            "450 Townsend Street, San Francisco, California 94107."
        ),
    ),
    "ibm-granite": ModelOrigin(
        country=PROVIDER_JURISDICTION_US,
        lab_name="IBM Research",
        source_url="https://research.ibm.com/blog/introducing-granite-4-2",
        note=(
            "IBM Research identifies Granite 4.2 as its model family. IBM's "
            "corporate contact page lists International Business Machines "
            "Corporation in Armonk, New York, United States "
            "(https://www.ibm.com/contact/global)."
        ),
    ),
    # --- Canada ---
    "cohere": ModelOrigin(
        country=PROVIDER_JURISDICTION_CA,
        lab_name="Cohere",
        source_url="https://cohere.com/privacy",
        note=(
            "Cohere Inc., 171 John Street, Suite 200, Toronto, ON Canada, "
            "described in its own privacy policy as a Canadian company subject "
            "to Canadian federal privacy laws."
        ),
    ),
    # --- France ---
    "mistralai": ModelOrigin(
        country=PROVIDER_JURISDICTION_FR,
        lab_name="Mistral AI",
        source_url="https://legal.mistral.ai/legal-notice",
        note=(
            "Mistral AI is a French SAS registered at 15 rue des Halles, 75001 "
            "Paris, RCS Paris 952 418 325."
        ),
    ),
    # --- Germany ---
    "jina-ai": ModelOrigin(
        country=PROVIDER_JURISDICTION_DE,
        lab_name="Jina AI",
        source_url="https://jina.ai/en-US/contact-sales/",
        note=(
            "Jina's first-party company page identifies Jina AI GmbH as the "
            "company headquarters in Germany and the issuer of API invoices."
        ),
    ),
    "black-forest-labs": ModelOrigin(
        country=PROVIDER_JURISDICTION_DE,
        lab_name="Black Forest Labs",
        source_url="https://bfl.ai/legal/imprint",
        note=(
            "Black Forest Labs' imprint names BFL GmbH and gives its registered "
            "address in Freiburg im Breisgau, Germany."
        ),
    ),
    # --- Israel ---
    "decart": ModelOrigin(
        country=PROVIDER_JURISDICTION_IL,
        lab_name="Decart",
        source_url="https://www.decart.ai/articles/sequoia-backed-decart-raises-21m-in-seed-funding",
        note=(
            "Decart's own company article identifies the lab that built its "
            "Lucy and Oasis models as an Israeli startup."
        ),
    ),
    # --- South Korea ---
    "upstage": ModelOrigin(
        country=PROVIDER_JURISDICTION_KR,
        lab_name="Upstage",
        source_url="https://www.upstage.ai/privacy-policy/updated-jun-01-2026",
        note=(
            "Upstage's privacy policy gives its company address in Gangnam-gu, "
            "Seoul, Republic of Korea."
        ),
    ),
    # --- China ---
    "qwen": _MODEL_ORIGIN_CN_ALIBABA,
    "Qwen": _MODEL_ORIGIN_CN_ALIBABA,
    "deepseek": _MODEL_ORIGIN_CN_DEEPSEEK,
    "z-ai": _MODEL_ORIGIN_CN_ZHIPU,
    "zai-org": _MODEL_ORIGIN_CN_ZHIPU,
    "minimax": _MODEL_ORIGIN_CN_MINIMAX,
    "minimaxai": _MODEL_ORIGIN_CN_MINIMAX,
    "MiniMaxAI": _MODEL_ORIGIN_CN_MINIMAX,
    "xiaomi": _MODEL_ORIGIN_CN_XIAOMI,
    "stepfun": _MODEL_ORIGIN_CN_STEPFUN,
    # StepFun's native publisher: https://huggingface.co/stepfun-ai/Step-3.5-Flash
    "stepfun-ai": _MODEL_ORIGIN_CN_STEPFUN,
    "moonshotai": ModelOrigin(
        country=PROVIDER_JURISDICTION_CN,
        lab_name="Moonshot AI (Kimi)",
        source_url="https://www.moonshot.ai/about",
        note=(
            "Beijing Moonshot AI Technology Co., Ltd. gives its address as "
            "Haidian District, Beijing, China."
        ),
    ),
    "bytedance": ModelOrigin(
        country=PROVIDER_JURISDICTION_CN,
        lab_name="ByteDance (Seed, Doubao)",
        source_url="https://en.wikipedia.org/wiki/ByteDance",
        note=(
            "ByteDance is headquartered in Haidian, Beijing, China, while its "
            "associated entity ByteDance Ltd is incorporated in the Cayman "
            "Islands. ByteDance's own site lists offices in roughly 120 cities "
            "without naming a headquarters."
        ),
    ),
    "tencent": ModelOrigin(
        country=PROVIDER_JURISDICTION_CN,
        lab_name="Tencent (Hunyuan)",
        source_url=(
            "https://static.www.tencent.com/storage/uploads/2019/11/09/"
            "da62661e976ea6cf64551dc5cdf079ea.pdf"
        ),
        note=(
            "Tencent Holdings Limited's 2018 annual report gives its group head "
            "office as Tencent Binhai Towers, Nanshan District, Shenzhen, PRC, "
            "with a principal place of business in Hong Kong."
        ),
    ),
    "inclusionai": ModelOrigin(
        country=PROVIDER_JURISDICTION_CN,
        lab_name="Ant Group (inclusionAI: Ling, Ring)",
        source_url="https://huggingface.co/inclusionAI",
        note=(
            "The inclusionAI organisation describes itself as the home of Ant "
            "Group's AGI initiative, and Ant Group's own offices page gives its "
            "principal business office as Z Space, No. 556 Xixi Road, Hangzhou, "
            "China (https://www.antgroup.com/en/about/our-offices)."
        ),
    ),
    "kwaipilot": ModelOrigin(
        country=PROVIDER_JURISDICTION_CN,
        lab_name="Kuaishou (Kwaipilot KAT)",
        source_url="https://huggingface.co/Kwaipilot",
        note=(
            "The Kwaipilot organisation describes itself as the AI team from "
            "Kuaishou, whose head office is in Haidian District, Beijing, PRC "
            "per its HKEX annual report "
            "(https://www1.hkexnews.hk/listedco/listconews/sehk/2022/0419/2022041900053.pdf)."
        ),
    ),
    # --- No single creator country ---
    "zro": ModelOrigin(
        country=None,
        lab_name="Zro / MoonMath (API model namespace)",
        source_url="https://zro.moonmath.ai/docs/models",
        note=(
            "Checked Zro's model documentation on 2026-11-04: Dolly 1 and "
            "Dolly 2 are GLM variants, and Abyss 1 is a DeepSeek variant. "
            "The API namespace combines upstream weights with provider variants "
            "without establishing a single creator country. EU/US inference "
            "placement is not model-creator country."
        ),
    ),
    "decision-models": ModelOrigin(
        country=None,
        lab_name="Baseten / Base Labs decision-model namespace",
        source_url="https://www.baseten.co/blog/decisions-for-a-penny-introducing-joey-1/",
        note=(
            "Baseten's October 29 announcement identifies Base Labs as the "
            "post-training team for joey-1, elephant-1, and mammoth-1, built "
            "from Qwen3.5 weights. This API namespace does not establish a "
            "single origin country for the underlying weights and post-training. "
            "It is distinct from the decisionmodelsio serving namespace; "
            "neither provider jurisdiction is inferred as model origin."
        ),
    ),
    "sao10k": _MODEL_ORIGIN_INDEPENDENT_SAO10K,
    "Sao10K": _MODEL_ORIGIN_INDEPENDENT_SAO10K,
    "general-reasoning": ModelOrigin(
        country=None, lab_name="General Reasoning", source_url="https://www.gr.inc/releases/relic",
        note="The Relic announcement identifies the lab but does not specify the country of development.",
    ),
    "heabsy": ModelOrigin(
        country=None, lab_name="Heabsy (API model namespace)",
        source_url="https://api.heabsy.com/v1/models",
        note="Heabsy's API lists serving IDs, not a verified country of development for these editions.",
    ),
    "lebrel": ModelOrigin(
        country=None, lab_name="Lebrel (API model namespace)",
        source_url="https://attested.lebrel.ai/v1/models",
        note="Lebrel's API lists serving IDs, not a verified country of development for these editions.",
    ),
    "openuncensored": ModelOrigin(
        country=None, lab_name="OpenUncensored (API model namespace)",
        source_url="https://api.openuncensored.com/v1/models",
        note="OpenUncensored's API lists serving IDs, not a verified country of development for these editions.",
    ),
    "refuseless": ModelOrigin(
        country=None, lab_name="Refuseless (API model namespace)",
        source_url="https://api.refuseless.com/v1/models",
        note="Refuseless's API lists serving IDs, not a verified country of development for these editions.",
    ),
    "lyber": ModelOrigin(
        country=None, lab_name="Lyber (API model namespace)",
        source_url="https://www.lyber.ai/docs/models/",
        note="These IDs select different abliterated checkpoints. The US operator's "
             "jurisdiction does not establish a common country of origin for their weights.",
    ),
    "abliteration": ModelOrigin(
        country=None, lab_name="Abliteration (API model namespace)",
        source_url="https://docs.abliteration.ai/models",
        note="Provider model names do not establish a single model-creator country.",
    ),
    "abliterate": ModelOrigin(
        country=None,
        lab_name="Abliterate (API model namespace)",
        source_url="https://abliterate.ai/docs",
        note=(
            "These are Abliterate's API model names. The origin country and "
            "underlying model creators are not verified; the serving namespace "
            "does not establish where the model weights were built."
        ),
    ),
    "dealignai": ModelOrigin(
        country=None,
        lab_name="dealign.ai (modified open weights)",
        source_url="https://dealign.ai/",
        note=(
            "dealign.ai edits other labs' open weights to change refusal behavior. "
            "Its DeepSeek and GLM releases start from Chinese labs' weights. Its "
            "site and Hugging Face profile name no country or legal entity, so no "
            "creator country is recorded."
        ),
    ),
    "zero-g": ModelOrigin(
        country=None,
        lab_name="0G (0GM fine-tunes of Qwen weights)",
        source_url="https://huggingface.co/0G-AI/0GM-1.0-35B-A3B-0427",
        note=(
            "The zero-g ingest assigns this prefix only to 0G's own 0GM ids; "
            "other models 0G hosts keep their makers' prefixes. The model card "
            "lists Qwen/Qwen3.6-35B-A3B as the base of these fine-tunes, so "
            "the weights start at a Chinese lab. 0G's model page credits the "
            "0G Foundation, a Cayman Islands foundation company, while the "
            "page footer and the 0g.ai privacy policy name 0G Labs (Zero "
            "Gravity Labs, Inc., Delaware). With the base weights from one "
            "country and the fine-tuner's entity split across two others, no "
            "single creator country is recorded. 0G's serving jurisdiction "
            "is on the zero-g provider row and is not read as model origin."
        ),
    ),
    "aion-labs": ModelOrigin(
        country=None,
        lab_name="Aion Labs",
        source_url="https://www.aionlabs.ai/docs/quickstart/",
        note=(
            "The official API documentation identifies Aion Labs as the model "
            "publisher but does not name a legal entity or country. It is not "
            "treated as the unrelated pharma venture studio at aionlabs.com."
        ),
    ),
    "scaledown": ModelOrigin(
        country="US",
        lab_name="ScaleDown",
        source_url="https://scaledown.ai/dpa",
        note=(
            "Carbon ScaleDown, Inc., a Delaware corporation, publishes these "
            "task-specific models. This identifies the publisher, not a claim "
            "that its undisclosed underlying model weights are open or US-origin."
        ),
    ),
    "neurometric": ModelOrigin(
        country=None,
        lab_name="Neurometric AI",
        source_url=(
            "https://blog.neurometric.ai/p/"
            "introducing-the-neurometric-slm-marketplace"
        ),
        note=(
            "Neurometric publishes the task-specific endpoints under this namespace. "
            "Its public model materials do not identify a legal entity or headquarters, "
            "so no creator country is inferred from the provider's serving region."
        ),
    ),
    "thedrummer": ModelOrigin(
        country=None,
        lab_name="TheDrummer",
        source_url="https://huggingface.co/TheDrummer/models",
        note=(
            "The models are published by a pseudonymous Hugging Face account "
            "that does not disclose a legal entity or country."
        ),
    ),
    "lightning-ai": ModelOrigin(
        country=None,
        lab_name="Lightning AI (serving namespace)",
        source_url=None,
        note=(
            "Not a creator prefix: these ids are Lightning AI's hosted routes "
            "for weights built elsewhere — DeepSeek's V4 Pro, OpenAI's gpt-oss, "
            "NVIDIA's Nemotron — so origin varies per model and is read from "
            "those labs' rows instead."
        ),
    ),
    "tinfoil": ModelOrigin(
        country=None,
        lab_name="Tinfoil (serving namespace)",
        source_url="https://docs.tinfoil.sh/models/available-models",
        note="The three Decision tiers serve vllm-sr d3 checkpoints. The host's location is not the origin of the weights.",
    ),
    "cerebras": ModelOrigin(
        country=None,
        lab_name="Cerebras (serving namespace)",
        source_url=None,
        note=(
            "Not a creator prefix: these ids are Cerebras-served routes for "
            "weights built elsewhere — OpenAI's gpt-oss, Z.ai's GLM, Google's "
            "Gemma. Cerebras Systems Inc. is itself a US company with principal "
            "executive offices in Sunnyvale, California, which is recorded as "
            "the cerebras PROVIDER jurisdiction, not as a model origin."
        ),
    ),
    "coralbricks": ModelOrigin(
        country=None,
        lab_name="Coral Bricks (serving namespace)",
        source_url="https://www.coralbricks.ai/models",
        note=(
            "Not a creator prefix: the coralbricks ingest namespaces Coral "
            "Bricks' unqualified upstream ids under its own slug. Checked "
            "coralbricks.ai and its models page on 2026-12-03: the ids are "
            "Value, Standard and Fast serving tiers of DeepSeek V4.1 Flash "
            "and a Value tier of Amazon Ergo 1.0, and Coral Bricks claims no "
            "training or fine-tuning of them. Origin varies per model and is "
            "read from those labs' rows. Coral Bricks AI Inc.'s US home is "
            "the coralbricks PROVIDER jurisdiction, not a model origin."
        ),
    ),
    **{
        slug: ModelOrigin(
            country=None,
            lab_name="Decision Models (serving namespace)",
            source_url="https://decisionmodels.io/models",
            note=(
                "Decision Models' regional profiles serve open-weight "
                "decision models. The serving company's German jurisdiction "
                "does not establish the origin of the underlying weights."
            ),
        )
        for slug in ("decisionmodelsio", "decisionmodelsio-eu")
    },
}

# Vendor prefixes at or above this many catalog models must have a MODEL_ORIGINS
# row. Three is the smallest count that is a family rather than a one-off route:
# it keeps every lab whose weights appear as a series in the catalog under
# citation, without forcing a country onto single mirrored uploads whose
# publisher TrustedRouter has no primary source for. Prefixes below the
# threshold are welcome in the table and several are already there.
MODEL_ORIGIN_REQUIRED_MODEL_COUNT = 3


def model_origin_for_model_id(model_id: str) -> ModelOrigin | None:
    """Identify the maker of the weights, which may differ from the serving namespace."""
    # https://huggingface.co/Qwen/Qwen3-Reranker-8B
    if model_id == "fireworks/qwen3-reranker-8b":
        return MODEL_ORIGINS["qwen"]
    prefix, _, rest = model_id.partition("/")
    if not rest:
        return None
    return MODEL_ORIGINS.get(prefix)


# A model's publisher is its maker, named by the author prefix of its id (`qwen`
# in `qwen/qwen3.7-max`) and never by Model.provider: that is the default route,
# which for an author without a routing mapping is whichever host lists the
# model first. Routing reads catalog_ingest._AUTHOR_TO_PROVIDER_SLUG, which is a
# different map: it sends meta-llama to Cerebras.
#
# An author is listed here only when a PROVIDERS entry is its maker's own API.
# Hosts and resellers are not, including a multi-lab hosting catalog that a
# maker's own company runs (NVIDIA NIM, Microsoft Azure AI Foundry). A TrustedRouter orchestration
# is published by TrustedRouter, not by its internal selector host.
MAKER_PROVIDER_BY_AUTHOR: dict[str, str] = {
    # The maker's API under the author's own name.
    "aion-labs": "aion-labs",
    "alibaba": "alibaba",
    "anthropic": "anthropic",
    "baidu": "baidu",
    "cohere": "cohere",
    "decart": "decart",
    "deepseek": "deepseek",
    "inception": "inception",
    "kling": "kling",
    "krea": "krea",
    "meta": "meta",
    "meta-llama": "meta",
    "minimax": "minimax",
    "mistral": "mistral",
    "morph": "morph",
    "neurometric": "neurometric",
    "openai": "openai",
    "parasail": "parasail",
    "perplexity": "perplexity",
    "poolside": "poolside",
    "recraft": "recraft",
    "reka": "reka",
    "runway": "runway",
    "scaledown": "scaledown",
    "stepfun": "stepfun",
    "subquadratic": "subquadratic",
    "tencent": "tencent",
    "thinkingmachines": "thinkingmachines",
    "trustedrouter": "trustedrouter",
    "upstage": "upstage",
    "voyage": "voyage",
    "xiaomi": "xiaomi",
    "zero-g": "zero-g",
    # The maker's API under another name.
    "arcee-ai": "arcee",
    "black-forest-labs": "bfl",
    "bytedance": "byteplus",
    "bytedance-seed": "byteplus",
    "deepseek-ai": "deepseek",
    # Alibaba's Tongyi labs (Fun-Audio, Z-Image, Wan) publish through Model Studio.
    "funaudiollm": "alibaba",
    "google": "google-ai-studio",
    "jina-ai": "jina",
    # Kuaishou's own platform for its Kwaipilot KAT models, under their native ids.
    "kwaipilot": "streamlake",
    "lightricks": "ltx",
    "minimaxai": "minimax",
    "mistralai": "mistral",
    "moonshot": "kimi",
    "moonshotai": "kimi",
    # Mistral NeMo, built with NVIDIA, is on Mistral's own API.
    "nv-mistralai": "mistral",
    # Baidu's PaddlePaddle models (PaddleOCR-VL) are on Baidu's Qianfan API.
    "paddlepaddle": "baidu",
    "qwen": "alibaba",
    "sakana-ai": "sakana",
    "stepfun-ai": "stepfun",
    # GLM's original Tsinghua organisation; Z.ai now publishes GLM.
    "thudm": "zai",
    "tongyi-mai": "alibaba",
    "typesafe-ai": "typesafe",
    "wan-ai": "alibaba",
    "x-ai": "grok",
    "xai": "grok",
    "xiaomimimo": "xiaomi",
    "z-ai": "zai",
    "zai-org": "zai",
    "zhipu": "zai",
    "zhipuai": "zai",
}

# Author prefixes that name no maker: a host's namespace for other labs' weights
# (cerebras/gpt-oss-120b is OpenAI's model, fal/flux-1-schnell Black Forest
# Labs', lightning-ai/glm-5.3 Z.ai's; phala/* ids select Phala's hosted tier).
AUTHORS_NAMING_NO_MAKER = frozenset({"cerebras", "fal", "lightning-ai", "phala"})


def _model_author(model_id: str) -> str:
    # Only the three reviewed aliases are hosted checkpoints, not the entire namespace.
    return TINFOIL_DECISIONS.get(model_id, model_id).split("/", 1)[0].lower()


def maker_provider_slug(model_id: str) -> str | None:
    """The PROVIDERS slug of the model maker's own API, when TrustedRouter has one."""
    author = _model_author(model_id)
    if author in AUTHORS_NAMING_NO_MAKER:
        return None
    slug = MAKER_PROVIDER_BY_AUTHOR.get(author)
    return slug if slug in PROVIDERS else None


# Hosts a model maker's company runs besides the API above. They deliver a
# prompt to the vendor as surely as its own API does: Google runs Vertex AI,
# Microsoft runs Azure AI Foundry and NVIDIA runs NIM.
MAKER_OPERATED_HOSTS_BY_AUTHOR: dict[str, frozenset[str]] = {
    "google": frozenset({"google-vertex"}),
    "microsoft": frozenset({"azure"}),
    "nvidia": frozenset({"nvidia-nim"}),
}


def model_vendor_provider_slugs(model_id: str) -> frozenset[str]:
    """Every PROVIDERS entry that delivers a prompt to the model's own vendor.

    That is the maker's own API, the hosts its company runs, and a provider
    named like the model's author.
    """
    author = _model_author(model_id)
    if author in AUTHORS_NAMING_NO_MAKER:
        return frozenset()
    slugs = set(MAKER_OPERATED_HOSTS_BY_AUTHOR.get(author, ()))
    maker = maker_provider_slug(model_id)
    if maker is not None:
        slugs.add(maker)
    if author in PROVIDERS:
        slugs.add(author)
    return frozenset(slug for slug in slugs if slug in PROVIDERS)
