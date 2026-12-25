"""Reviewed managed-account retention, independent of automatic model discovery.

A provider's ZDR contract does not approve future models or safety-retention
products. OpenAI/Vertex reviews restrict existing account claims. Bedrock
Runtime additionally enforces its reviewed regional policy before each call;
its exact-profile approval never upgrades the provider-wide Mantle posture.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from trusted_router.doubleword import REVIEWED_MODELS as DOUBLEWORD_MODELS
from trusted_router.provider_contracts import BEDROCK_RUNTIME_PROFILES, SUBQ_MODELS

RetentionMode = Literal[
    "zero_retention", "no_store", "private_safety_processing", "safety_retention",
    "durable_cache", "unverified",
]

OPENAI_DATA_URL = "https://developers.openai.com/api/docs/guides/your-data"
OPENAI_PSP_URL = "https://developers.openai.com/api/docs/guides/private-safety-processing"
VERTEX_DATA_URL = (
    "https://docs.cloud.google.com/gemini-enterprise-agent-platform/resources/zero-data-retention"
)
VERTEX_SAFETY_URL = (
    "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/abuse-monitoring"
)
BEDROCK_RETENTION_URL = "https://docs.aws.amazon.com/bedrock/latest/userguide/data-retention.html"
AZURE_DATA_URL = "https://learn.microsoft.com/en-us/azure/foundry/responsible-ai/openai/data-privacy"
COHERE_DATA_URL = "https://cohere.com/security"
DOUBLEWORD_DATA_URL = "https://doubleword.ai/zdr-dpa/"
SUBQ_DATA_URL = "https://docs.subq.ai/using-the-api/data-retention/"


@dataclass(frozen=True)
class RetentionPolicy:
    mode: RetentionMode
    label: str
    detail: str
    source_url: str
    # Bounds are separate: OpenAI PSP mandates AT LEAST 30 days, not a
    # universal maximum of 30 days for every customer-controlled bucket.
    minimum_days: int | None = None
    maximum_days: int | None = None
    storage_control: str | None = None
    human_review: bool | None = None
    reviewed_on: str = "2026-10-28"

    @property
    def permits_strict_zdr(self) -> bool:
        return self.mode == "zero_retention"

    @property
    def permits_no_store(self) -> bool:
        return self.mode in {"zero_retention", "no_store"}

    def metadata(self) -> dict[str, object]:
        return {**asdict(self), "permits_strict_zdr": self.permits_strict_zdr}


OPENAI_ZDR = RetentionPolicy(
    "zero_retention", "ZDR - TR-funded",
    "The managed OpenAI organization and Default project use ordinary Zero Data "
    "Retention, not PSP, as verified on October 28, 2026. This exact existing "
    "model is reviewed; future models do not inherit approval. BYOK is not covered.",
    OPENAI_DATA_URL,
)
OPENAI_PSP = RetentionPolicy(
    "private_safety_processing", "Private safety processing (PSP)",
    "Encrypted safety records are retained in customer-controlled storage for at "
    "least 30 days and reviewed automatically in an attested runtime. For a managed "
    "route, customer-controlled means TrustedRouter-controlled, not the end user's "
    "storage. This is not strict ZDR or proof of confidential model inference.",
    OPENAI_PSP_URL, minimum_days=30, storage_control="trustedrouter", human_review=False,
)
OPENAI_DURABLE_CACHE = RetentionPolicy(
    "durable_cache", "Encrypted cache - up to 24 hours",
    "This model may retain encrypted key/value tensors in GPU-local storage for "
    "up to 24 hours, even on an ordinary ZDR account. GPT-5.5 rejects in-memory-only "
    "retention; newer families' cache TTL is a minimum, not a deletion deadline. "
    "No verified in-memory-only configuration is enforced for this route, so it "
    "is excluded from strict ZDR. This is not PSP safety logging.",
    "https://developers.openai.com/api/docs/guides/prompt-caching",
    maximum_days=1, storage_control="openai",
)
VERTEX_ZDR = RetentionPolicy(
    "zero_retention", "ZDR - TR-funded",
    "This reviewed route uses TrustedRouter's contracted managed Vertex account. "
    "Safety-retention models, durable caching and unreviewed routes are excluded "
    "from strict ZDR. No Google Search/Maps grounding or Live session resumption.",
    VERTEX_DATA_URL,
)
VERTEX_DURABLE_CACHE = RetentionPolicy(
    "durable_cache", "Cache remediation - review pending",
    "Durable implicit caching was disabled on the managed Vertex project on "
    "October 29, 2026; four regional checks confirmed EPHEMERAL memory-only caching. "
    "Previously cached inputs may persist for up to 24 hours. This route remains "
    "excluded from strict ZDR until prior data expiration and model-specific terms "
    "and feature exceptions are reviewed. BYOK is not covered.",
    VERTEX_DATA_URL, maximum_days=1, storage_control="google", reviewed_on="2026-10-29",
)
VERTEX_SAFETY_RETENTION = RetentionPolicy(
    "safety_retention", "Safety retention - up to 30 days",
    "Vertex Advanced AI logs prompts and responses for up to 30 days for abuse "
    "monitoring, with authorized human review possible. These logs are not "
    "CMEK-encrypted. This is not strict ZDR and is not OpenAI's PSP product.",
    VERTEX_SAFETY_URL, maximum_days=30, storage_control="google", human_review=True,
)
VERTEX_FRONTIER_RETENTION = RetentionPolicy(
    "safety_retention", "Frontier safety retention - up to 30 days",
    "Google Frontier Model safety logs can be retained in the customer's environment "
    "for up to 30 days. Human review depends on the governing agreement; no "
    "human-review exemption is inferred here. Not strict ZDR, regardless of Google's "
    "ZDR-aligned terminology. This is separate from OpenAI PSP.",
    VERTEX_SAFETY_URL, maximum_days=30, storage_control="customer_environment",
)
BEDROCK_RUNTIME_ZDR = RetentionPolicy(
    "zero_retention", "ZDR - managed Bedrock Runtime",
    "This exact US Claude inference profile uses the managed Bedrock Runtime "
    "account with retention set to none in us-east-1, us-east-2 and us-west-2. "
    "The gateway verifies all three policies before every inference and refuses "
    "unverified policies. This does not cover Mantle, BYOK, global profiles or "
    "other models. It is policy-backed ZDR, not confidential compute or E2EE.",
    BEDROCK_RETENTION_URL, reviewed_on="2026-10-29",
)
AZURE_FOUNDRY_ZDR = RetentionPolicy(
    "zero_retention", "ZDR - TR-funded Azure Foundry",
    "This reviewed Azure-hosted Foundry route uses TrustedRouter's approved managed "
    "resource, verified with ContentLogging=false on November 12, 2026. Prompts and "
    "completions are not stored for abuse monitoring or reviewed by humans; "
    "automated real-time safety checks may still run. Stateful services, partner-hosted "
    "models, Azure Speech previews, unreviewed routes and BYOK are outside this approval.",
    AZURE_DATA_URL, maximum_days=0, human_review=False, reviewed_on="2026-11-12",
)

# Frozen review, not generated from provider manifests. Discovery must never
# append to this allowlist automatically. A mutable cross-model alias such as
# chat-latest intentionally stays unverified.
_OPENAI_REVIEWED_IDS = frozenset({
    "gpt-3.5-turbo", "gpt-3.5-turbo-0125", "gpt-4-0613",
    "gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano", "gpt-4o", "gpt-4o-mini",
    "gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-5-pro", "gpt-5.1",
    "gpt-5.2", "gpt-5.2-pro", "gpt-5.3-codex",
    "gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.4-pro",
    "gpt-image-2.5-flare", "gpt-image-2.5-sunburst",
    "gpt-image-2.6-flare", "gpt-image-2.6-sunburst",
    "o1", "o1-pro", "o3", "o3-mini", "o3-pro", "o4-mini",
    "text-embedding-3-small", "text-embedding-3-large", "text-embedding-ada-002",
})

COHERE_ZDR = RetentionPolicy(
    "zero_retention", "ZDR - TR-funded",
    "TrustedRouter's managed Cohere organization is covered by its ZDR agreement. "
    "This review covers the listed retrieval routes, not customer-supplied keys.",
    COHERE_DATA_URL, reviewed_on="2026-12-07",
)
_COHERE_REVIEWED_ROUTES = {
    "embed-v4.0": "embed-v4.0", "embed-english-v3.0": "embed-english-v3.0",
    "embed-multilingual-v3.0": "embed-multilingual-v3.0",
    "embed-5-fast": "embed-v5.0-fast", "embed-5-pro": "embed-v5.0-pro",
    "rerank-5-fast": "rerank-v5.0-fast", "rerank-5-pro": "rerank-v5.0-pro",
}

# Microsoft lists these as Models sold by Azure, governed by the same resource
# content-logging control. Speech/partner services use different contracts.
_AZURE_REVIEWED_ROUTES = {
    "cohere/command-a": "cohere-command-a",
    "microsoft/microsoft-decision-1": "tr-decision-1",
    "moonshotai/kimi-k2.5": "kimi-k2-5",
    "moonshotai/kimi-k2.6": "kimi-k2-6",
    "moonshotai/kimi-k2.7-code": "kimi-k2-7-code",
    "openai/gpt-5-mini": "gpt-5-mini",
    "x-ai/grok-4.1-fast-non-reasoning": "grok-4-1-fast-non-reasoning",
    "x-ai/grok-4.1-fast-reasoning": "grok-4-1-fast-reasoning",
    "x-ai/grok-4.20-non-reasoning": "grok-4-20-non-reasoning",
    "x-ai/grok-4.20-reasoning": "grok-4-20-reasoning",
}

SUBQ_NO_STORE = RetentionPolicy(
    "no_store", "No-store - flagged content exception",
    "Zero data retention is enabled on TrustedRouter's managed Subquadratic organization "
    "since 2026-12-25, covering our managed Chat Completions and Decisions routes, not "
    "other accounts. Content flagged for a potential violation of SubQ's terms or usage "
    "policy may be kept while it investigates, or longer when the law requires, and SubQ "
    "always records model, token counts and timing. Tracked as no-store, not strict ZDR.",
    SUBQ_DATA_URL, reviewed_on="2026-12-25",
)

# Exact canonical/upstream pairs prevent a catalog alias from changing the
# deployed model while retaining its predecessor's privacy approval.
REVIEWED_ROUTES: dict[tuple[str, str, str], RetentionPolicy] = {
    **{("doubleword", model, native): RetentionPolicy(
        "zero_retention", "ZDR - managed realtime",
        "Only the managed organization credential on this realtime route is qualified. "
        "Transient memory caches and operational metadata are permitted; batch is excluded.",
        DOUBLEWORD_DATA_URL, reviewed_on="2026-12-09",
    ) for native, model in DOUBLEWORD_MODELS.items()},
    **{("subquadratic", model, native): SUBQ_NO_STORE
       for native, model in SUBQ_MODELS.items()},
    **{("cohere", f"cohere/{name}", upstream): COHERE_ZDR
       for name, upstream in _COHERE_REVIEWED_ROUTES.items()},
    **{("azure", model, upstream): AZURE_FOUNDRY_ZDR
       for model, upstream in _AZURE_REVIEWED_ROUTES.items()},
    **{("amazon-bedrock", model, profile): BEDROCK_RUNTIME_ZDR
       for model, profile in BEDROCK_RUNTIME_PROFILES.items()},
    **{("openai", f"openai/{name}", name): OPENAI_ZDR for name in _OPENAI_REVIEWED_IDS},
    **{
        ("openai", f"openai/{name}", name): OPENAI_DURABLE_CACHE
        for name in (
            "gpt-5.5", "gpt-5.5-pro", "gpt-5.6-luna", "gpt-5.6-sol", "gpt-5.6-terra",
            "gpt-6-astra", "gpt-6-luna", "gpt-6-sol", "gpt-6.1-sol",
        )
    },
    **{
        ("google-vertex", f"google/{name}", name): VERTEX_ZDR
        for name in ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro")
    },
    ("google-vertex", "anthropic/claude-sonnet-4.6", "claude-sonnet-4-6"): VERTEX_ZDR,
}

_VERTEX_DURABLE_MODELS = frozenset({
    "gemini-3.1-flash-lite", "gemini-3.1-pro-preview", "gemini-3.5-flash",
    "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.7-flash",
    "gemini-3.8-flash", "gemini-4-argon",
})


def managed_retention_policy(
    provider: str, model_id: str, upstream_id: str | None, usage_type: str,
) -> RetentionPolicy | None:
    if provider not in {"openai", "google-vertex", "amazon-bedrock", "azure", "cohere", "doubleword", "subquadratic"}:
        return None
    source = {"openai": OPENAI_DATA_URL, "google-vertex": VERTEX_DATA_URL,
              "amazon-bedrock": BEDROCK_RETENTION_URL, "azure": AZURE_DATA_URL,
              "cohere": COHERE_DATA_URL, "doubleword": DOUBLEWORD_DATA_URL,
              "subquadratic": SUBQ_DATA_URL}[provider]
    if usage_type != "Credits":
        return RetentionPolicy(
            "unverified", "Customer account retention - unverified",
            "TrustedRouter's managed-account data controls do not apply to BYOK. "
            "This credential path is excluded from strict ZDR.", source,
        )
    upstream = upstream_id or ""
    if provider == "google-vertex":
        if any("claude-fable" in value or "claude-mythos" in value for value in (model_id, upstream)):
            return VERTEX_SAFETY_RETENTION
        if any("gemini-4-argon" in value and "cyber" in value.casefold() for value in (model_id, upstream)):
            return VERTEX_FRONTIER_RETENTION
        if upstream in _VERTEX_DURABLE_MODELS:
            return VERTEX_DURABLE_CACHE
    reviewed = REVIEWED_ROUTES.get((provider, model_id, upstream))
    if reviewed is not None:
        return reviewed
    return RetentionPolicy(
        "unverified", "Retention unverified - not strict ZDR",
        "This exact model and upstream ID have not been approved for strict ZDR "
        "under the current account controls. Provider-wide ZDR, no-training and "
        "successful inference are insufficient. Safety retention or other content "
        "storage may apply; the route is excluded until reviewed.", source,
    )


def provider_retention_notice(provider: str) -> str | None:
    if provider == "cohere":
        return COHERE_ZDR.detail
    if provider == "azure":
        return (
            "Modified abuse monitoring is approved and ContentLogging=false was "
            "verified on the managed Azure resource on November 12, 2026. Only "
            "the reviewed Azure-hosted Foundry routes qualify for ZDR. Partner-hosted "
            "services, Azure Speech previews, future models, stateful services and BYOK require separate "
            "review. Automated real-time safety checks may still run."
        )
    if provider == "amazon-bedrock":
        return (
            "ZDR is scoped to the reviewed managed Claude US Runtime profiles, "
            "with retention none verified in all three US destination regions "
            "before every request. Mantle and unreviewed profiles are not covered. "
            "Only routes whose gateway rollout has completed are available."
        )
    if provider == "openai":
        return (
            "Ordinary ZDR is active on the reviewed managed project (checked October 28, "
            "2026). PSP is not enabled there. Future models need their own review. "
            "Models with persistent cache state are excluded from strict ZDR even "
            "on this ordinary ZDR account. "
            "If PSP is enabled, encrypted safety records remain in TrustedRouter-controlled "
            "storage for at least 30 days; those routes must be labeled PSP and excluded "
            "from strict ZDR. BYOK never inherits our project settings."
        )
    if provider == "google-vertex":
        return (
            "Retention varies by model and feature. Durable caching was disabled on the "
            "managed project on October 29, 2026; four regional checks confirmed "
            "memory-only caching. Affected Gemini routes remain excluded from strict "
            "ZDR pending prior data expiration and model-specific review. "
            "Advanced AI and Google Frontier safety-retention routes are "
            "also excluded. Google's ZDR-aligned wording is not a no-retention guarantee. "
            "Unreviewed models do not inherit the managed-account ZDR contract."
        )
    return None
