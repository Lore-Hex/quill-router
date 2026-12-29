"""Privacy-posture logic for catalog providers and endpoints.

The PRIVACY_TIER_* integer values are stable API vocabulary. They are not an
implication ladder for raw technical flags: confidential compute describes
where plaintext is processed, while ZDR describes retention. The Confidential
product tier requires verified compute, E2EE and explicit ZDR together, from a
host that is not the model's own vendor. The TR gateway hop is always attested;
these values describe the upstream provider. Trusted additionally requires
membership in TrustedRouter's reviewed operator allowlist; it never replaces
any of the Confidential prerequisites.
Split out of the catalog.py god-module (#38); this module
depends only on the catalog_data leaf and therefore cannot create a cycle.
"""

from __future__ import annotations

from trusted_router.catalog_data import (
    _MODEL_PROVIDER_PRIVACY_OVERRIDES,
    _PHALA_STANDARD_PASSTHROUGH_PRIVACY_OVERRIDE,
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_NO_STORE,
    PRIVACY_TIER_STANDARD,
    PRIVACY_TIER_TRUSTED,
    PRIVACY_TIER_ZERO_RETENTION,
    PROVIDERS,
    TRUSTED_PROVIDER_SLUGS,
    ModelEndpoint,
    ModelProviderPrivacyOverride,
    Provider,
    model_vendor_provider_slugs,
)
from trusted_router.gateway_confidential_routes import (
    TRUSTED_MAPLE_MODELS,
    confidential_ai_managed_endpoint,
    local_gateway_endpoint,
    phala_managed_embedding,
    trusted_identity,
)
from trusted_router.managed_retention import managed_retention_policy
from trusted_router.provider_contracts import (
    DEEPSEEK_FLASH_1214,
    LOCAL_GATEWAY_MODELS,
    MAPLE_ERGO_MODEL_ID,
    MAPLE_INKLING_MODEL_ID,
    MAPLE_MODEL_ID,
    MAPLE_UNCENSORED_1214_MODEL_ID,
    maple_gateway_regions,
    maple_managed_endpoint,
)
from trusted_router.wafer_policy import wafer_zdr_support


def endpoint_retention_metadata(endpoint: ModelEndpoint) -> dict[str, object] | None:
    policy = managed_retention_policy(
        endpoint.provider, endpoint.model_id, endpoint.upstream_id, endpoint.usage_type,
    )
    if policy is None:
        return None
    return {
        **policy.metadata(),
        "strict_zdr_eligible": endpoint_zero_data_retention(endpoint) is True,
    }


def provider_confidential_inference(provider: Provider, *, prepaid: bool = False) -> bool:
    """Qualify a provider claim; prepaid ZDR applies only when explicitly selected."""
    return (
        provider.provider_confidential_compute is True
        and provider.provider_e2ee is True
        and (
            provider.provider_zero_data_retention is True
            or (prepaid and provider.prepaid_zero_data_retention is True)
        )
    )


def provider_privacy_tier(provider: Provider) -> int:
    """Return the provider's primary display posture.

    Enforcement must use ``endpoint_meets_privacy_requirement`` rather than
    comparing this value numerically.
    """
    if provider_confidential_inference(provider):
        if provider.slug in TRUSTED_PROVIDER_SLUGS:
            return PRIVACY_TIER_TRUSTED
        return PRIVACY_TIER_CONFIDENTIAL
    if provider.provider_zero_data_retention:
        return PRIVACY_TIER_ZERO_RETENTION
    if provider.stores_content is False:
        return PRIVACY_TIER_NO_STORE
    return PRIVACY_TIER_STANDARD


def _model_provider_privacy_override(
    model_id: str, provider_slug: str
) -> ModelProviderPrivacyOverride | None:
    if model_id in LOCAL_GATEWAY_MODELS and provider_slug == "trustedrouter":
        return ModelProviderPrivacyOverride(
            # Inherit all three technical prerequisites from the gateway.
            # The route-specific operator review cannot override a missing one.
            privacy_tier=PRIVACY_TIER_TRUSTED,
            provider_policy=(
                "TrustedRouter runs this model inside the same attested GCP gateway that terminates TLS. "
                "No upstream provider receives the text. The local worker exits after each request."
            ),
        )
    if provider_slug == "maple":
        if model_id != MAPLE_MODEL_ID and not maple_gateway_regions(model_id):
            return _unqualified_maple_privacy()
        if model_id in TRUSTED_MAPLE_MODELS:
            maple = PROVIDERS["maple"]
            worker, review = {
                DEEPSEEK_FLASH_1214: ("i03", 1210),
                MAPLE_UNCENSORED_1214_MODEL_ID: ("i04", 1236),
                MAPLE_INKLING_MODEL_ID: ("i02", 1003),
            }[model_id]
            return ModelProviderPrivacyOverride(
                privacy_tier=PRIVACY_TIER_CONFIDENTIAL,
                stores_content=False, provider_zero_data_retention=maple.prepaid_zero_data_retention,
                provider_confidential_compute=maple.provider_confidential_compute,
                provider_e2ee=maple.provider_e2ee,
                provider_policy="The measured gateway uses Maple Transport V2 and accepts only a front "
                "release Maple has signed for production or TrustedRouter has reproduced. "
                "The reviewed front routes this checkpoint only to its dedicated "
                f"attested {worker} worker. Managed requests have zero prompt and output retention; "
                "there is no plaintext or shared-provider fallback.",
                provider_policy_url=f"https://github.com/Lore-Hex/quill-cloud-proxy/pull/{review}",
            )
        if model_id == MAPLE_ERGO_MODEL_ID:
            return ModelProviderPrivacyOverride(
                privacy_tier=PRIVACY_TIER_CONFIDENTIAL,
                stores_content=False, provider_zero_data_retention=True,
                provider_confidential_compute=True, provider_e2ee=True,
                provider_policy="Managed API requests use Maple Transport V2. The measured gateway "
                "accepts only a Maple front whose attested measurement Maple has signed for production "
                "or TrustedRouter has reproduced, as Maple's own SDK clients check. "
                "Prompt and output retention is disabled for this managed account. No plaintext fallback.",
                provider_policy_url="https://github.com/Lore-Hex/quill-cloud-proxy/blob/main/docs/providers/maple.md",
            )
    override = _MODEL_PROVIDER_PRIVACY_OVERRIDES.get(
        (model_id, provider_slug)
    ) or _MODEL_PROVIDER_PRIVACY_OVERRIDES.get((model_id, "*"))
    if override is not None or provider_slug != "wafer":
        return override

    zdr_supported = wafer_zdr_support(model_id)
    if zdr_supported is None:
        return None
    return ModelProviderPrivacyOverride(
        privacy_tier=(PRIVACY_TIER_ZERO_RETENTION if zdr_supported else PRIVACY_TIER_STANDARD),
        provider_zero_data_retention=zdr_supported,
        provider_policy=(
            "Wafer's model list last reported this model as ZDR, and Wafer states that "
            "every serverless request has zero data retention by default: it does "
            "not save prompts or outputs, may keep recent prompts in server memory "
            "for caching, and keeps request metadata."
            if zdr_supported
            else "Wafer's authenticated model catalog does not report ZDR support "
            "for this exact route."
        ),
    )


def _unqualified_maple_privacy() -> ModelProviderPrivacyOverride:
    return ModelProviderPrivacyOverride(
        privacy_tier=PRIVACY_TIER_STANDARD, stores_content=True,
        provider_zero_data_retention=False, provider_confidential_compute=False,
        provider_e2ee=False,
        provider_policy="Only the exact managed, release-pinned Maple workload is qualified.",
        provider_policy_url="https://maple.ai/privacy",
    )


def _endpoint_privacy_override(
    endpoint: ModelEndpoint,
) -> ModelProviderPrivacyOverride | None:
    if endpoint.model_id in LOCAL_GATEWAY_MODELS and not local_gateway_endpoint(endpoint):
        return ModelProviderPrivacyOverride(
            privacy_tier=PRIVACY_TIER_STANDARD, stores_content=True, provider_zero_data_retention=False,
            provider_confidential_compute=False, provider_e2ee=False,
        )
    if endpoint.provider == "maple" and not maple_managed_endpoint(
        endpoint.model_id, endpoint.upstream_id, endpoint.usage_type,
    ):
        return _unqualified_maple_privacy()
    retention = managed_retention_policy(
        endpoint.provider, endpoint.model_id, endpoint.upstream_id, endpoint.usage_type,
    )
    if retention is not None and not retention.permits_strict_zdr:
        no_store = retention.permits_no_store
        return ModelProviderPrivacyOverride(
            privacy_tier=PRIVACY_TIER_NO_STORE if no_store else PRIVACY_TIER_STANDARD,
            stores_content=not no_store,
            provider_zero_data_retention=False,
            provider_policy=retention.detail,
            provider_policy_url=retention.source_url,
        )
    if confidential_ai_managed_endpoint(endpoint):
        # ZDR and confidential compute remain independent provider prerequisites.
        return ModelProviderPrivacyOverride(
            privacy_tier=PRIVACY_TIER_CONFIDENTIAL,
            provider_confidential_compute=PROVIDERS[endpoint.provider].provider_confidential_compute,
            provider_e2ee=True,
            provider_policy=(
                "Managed text only. The gateway verifies Confidential AI's measured cluster, "
                "routing policy and serving TLS certificate before sending the request. "
                "GPU checks run inside the measured guest at boot, not per request. "
                "No prompt or completion retention; operational and billing metadata are retained."
            ),
            provider_policy_url="https://github.com/Lore-Hex/quill-cloud-proxy/pull/1153",
        )
    if endpoint.provider == "amazon-bedrock" and retention is not None:
        # Exact canonical/profile/managed-key pairs only. The provider-wide
        # Mantle posture remains unchanged; no future Claude inherits this.
        return ModelProviderPrivacyOverride(
            privacy_tier=PRIVACY_TIER_ZERO_RETENTION,
            stores_content=False,
            provider_zero_data_retention=True,
            provider_confidential_compute=False,
            provider_e2ee=False,
            provider_policy=retention.detail,
            provider_policy_url=retention.source_url,
        )
    if endpoint.provider == "phala":
        if phala_managed_embedding(endpoint):
            return ModelProviderPrivacyOverride(
                privacy_tier=PRIVACY_TIER_CONFIDENTIAL,
                provider_confidential_compute=PROVIDERS["phala"].provider_confidential_compute,
                provider_e2ee=True,
                provider_policy=(
                    "Managed text embeddings only. The gateway pins Phala's attested front "
                    "and worker session, checks measured GPU boot evidence, and verifies "
                    "the signed request and response hashes before returning vectors."
                ),
                provider_policy_url="https://phala.com/confidential-ai-models/verification",
            )
        # For chat, only the exact phala/* upstream namespace selects Phala's
        # Confidential AI route. Fail closed for missing or upstream-author
        # IDs so a newly discovered pass-through model cannot inherit the
        # provider-wide TEE/ZDR posture before a human reviews it.
        upstream_id = (endpoint.upstream_id or "").strip().casefold()
        if upstream_id.startswith("phala/"):
            return None
        return _PHALA_STANDARD_PASSTHROUGH_PRIVACY_OVERRIDE
    return _model_provider_privacy_override(endpoint.model_id, endpoint.provider)


def served_by_model_vendor(model_id: str, provider_slug: str) -> bool:
    """Whether this route delivers the prompt to the model's own vendor.

    A Confidential request never reaches the model vendor. TrustedRouter's own
    models are exempt: a Confidential request already trusts the attested
    gateway that TrustedRouter runs.
    """
    return provider_slug != "trustedrouter" and provider_slug in model_vendor_provider_slugs(
        model_id
    )


def model_provider_privacy_tier(model_id: str, provider_slug: str) -> int:
    tier = _model_provider_privacy_tier(model_id, provider_slug)
    if tier in {PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_TRUSTED} and served_by_model_vendor(model_id, provider_slug):
        # Confidential already required ZDR from this route.
        return PRIVACY_TIER_ZERO_RETENTION
    return tier


def _model_provider_privacy_tier(model_id: str, provider_slug: str) -> int:
    override = _model_provider_privacy_override(model_id, provider_slug)
    if (
        model_provider_confidential_compute(model_id, provider_slug) is True
        and model_provider_e2ee(model_id, provider_slug) is True
        and model_provider_zero_data_retention(model_id, provider_slug) is True
    ):
        if (provider_slug in TRUSTED_PROVIDER_SLUGS and (provider_slug != "maple" or model_id in TRUSTED_MAPLE_MODELS)
                or (model_id in LOCAL_GATEWAY_MODELS and provider_slug == "trustedrouter")):
            return PRIVACY_TIER_TRUSTED
        return PRIVACY_TIER_CONFIDENTIAL
    if override is not None:
        if override.privacy_tier not in {PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_TRUSTED}:
            return override.privacy_tier
        if model_provider_zero_data_retention(model_id, provider_slug) is True:
            return PRIVACY_TIER_ZERO_RETENTION
        return PRIVACY_TIER_NO_STORE if override.stores_content is False else PRIVACY_TIER_STANDARD
    return provider_privacy_tier(PROVIDERS[provider_slug])


def endpoint_privacy_tier(endpoint: ModelEndpoint) -> int:
    if endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_TRUSTED):
        return PRIVACY_TIER_TRUSTED
    if endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL):
        return PRIVACY_TIER_CONFIDENTIAL
    if endpoint_zero_data_retention(endpoint) is True:
        return PRIVACY_TIER_ZERO_RETENTION
    if not endpoint_stores_content(endpoint):
        return PRIVACY_TIER_NO_STORE
    return PRIVACY_TIER_STANDARD


def endpoint_stores_content(endpoint: ModelEndpoint) -> bool:
    """Return the retention posture for this exact provider/model route."""
    override = _endpoint_privacy_override(endpoint)
    if override is not None and override.stores_content is not None:
        return override.stores_content
    if endpoint_zero_data_retention(endpoint) is True:
        return False
    if override is not None and override.privacy_tier in {
        PRIVACY_TIER_NO_STORE,
        PRIVACY_TIER_ZERO_RETENTION,
    }:
        return False
    return PROVIDERS[endpoint.provider].stores_content


def endpoint_zero_data_retention(endpoint: ModelEndpoint) -> bool | None:
    """Return the ZDR guarantee that applies to this exact credential path.

    Read explicit route/provider/credential policy, never infer retention from
    TEE or E2EE. The Confidential tier consumes this result as a prerequisite;
    missing or false ZDR disqualifies the tier without changing technical flags.
    """
    override = _endpoint_privacy_override(endpoint)
    if override is not None and override.provider_zero_data_retention is not None:
        return override.provider_zero_data_retention
    provider = PROVIDERS[endpoint.provider]
    if endpoint.usage_type == "Credits" and provider.prepaid_zero_data_retention:
        return True
    return provider.provider_zero_data_retention


def endpoint_zero_data_retention_scope(endpoint: ModelEndpoint) -> str | None:
    """Describe why an endpoint qualifies without broadening the claim."""
    if endpoint_zero_data_retention(endpoint) is not True:
        return None
    override = _endpoint_privacy_override(endpoint)
    if override is not None and override.provider_zero_data_retention is True:
        return "model_endpoint"
    provider = PROVIDERS[endpoint.provider]
    if endpoint.usage_type == "Credits" and provider.prepaid_zero_data_retention:
        return "trustedrouter_prepaid"
    return "provider"


def model_provider_confidential_compute(model_id: str, provider_slug: str) -> bool | None:
    override = _model_provider_privacy_override(model_id, provider_slug)
    if override is not None and override.provider_confidential_compute is not None:
        return override.provider_confidential_compute
    return PROVIDERS[provider_slug].provider_confidential_compute


def model_provider_e2ee(model_id: str, provider_slug: str) -> bool | None:
    override = _model_provider_privacy_override(model_id, provider_slug)
    if override is not None and override.provider_e2ee is not None:
        return override.provider_e2ee
    return PROVIDERS[provider_slug].provider_e2ee


def endpoint_confidential_compute(endpoint: ModelEndpoint) -> bool | None:
    override = _endpoint_privacy_override(endpoint)
    if override is not None and override.provider_confidential_compute is not None:
        return override.provider_confidential_compute
    return PROVIDERS[endpoint.provider].provider_confidential_compute


def endpoint_e2ee(endpoint: ModelEndpoint) -> bool | None:
    override = _endpoint_privacy_override(endpoint)
    if override is not None and override.provider_e2ee is not None:
        return override.provider_e2ee
    return PROVIDERS[endpoint.provider].provider_e2ee


def endpoint_provider_policy(endpoint: ModelEndpoint) -> str:
    override = _endpoint_privacy_override(endpoint)
    if override is not None and override.provider_policy is not None:
        return override.provider_policy
    return PROVIDERS[endpoint.provider].provider_policy


def endpoint_provider_policy_url(endpoint: ModelEndpoint) -> str | None:
    override = _endpoint_privacy_override(endpoint)
    if override is not None and override.provider_policy_url is not None:
        return override.provider_policy_url
    return PROVIDERS[endpoint.provider].provider_policy_url


def endpoint_meets_privacy_requirement(endpoint: ModelEndpoint, requirement: int) -> bool:
    """Match one requested privacy guarantee without conflating dimensions.

    Confidential requires all three independent facts for the same endpoint:
    verified compute, provider E2EE, and explicit ZDR. Unknown fails closed.
    The model's own vendor never qualifies, whatever its flags.
    """
    if requirement == PRIVACY_TIER_STANDARD:
        return True
    if requirement == PRIVACY_TIER_NO_STORE:
        return not endpoint_stores_content(endpoint)
    if requirement == PRIVACY_TIER_ZERO_RETENTION:
        return endpoint_zero_data_retention(endpoint) is True
    if requirement in {PRIVACY_TIER_CONFIDENTIAL, PRIVACY_TIER_TRUSTED}:
        return (
            (requirement != PRIVACY_TIER_TRUSTED or trusted_identity(endpoint))
            and endpoint_confidential_compute(endpoint) is True
            and endpoint_e2ee(endpoint) is True
            and endpoint_zero_data_retention(endpoint) is True
            and not served_by_model_vendor(endpoint.model_id, endpoint.provider)
        )
    return False


def model_provider_zero_data_retention(model_id: str, provider_slug: str) -> bool | None:
    override = _model_provider_privacy_override(model_id, provider_slug)
    if override is not None and override.provider_zero_data_retention is not None:
        return override.provider_zero_data_retention
    return PROVIDERS[provider_slug].provider_zero_data_retention


def model_provider_policy(model_id: str, provider_slug: str) -> str:
    override = _model_provider_privacy_override(model_id, provider_slug)
    if override is not None and override.provider_policy is not None:
        return override.provider_policy
    return PROVIDERS[provider_slug].provider_policy


def model_provider_policy_url(model_id: str, provider_slug: str) -> str | None:
    override = _model_provider_privacy_override(model_id, provider_slug)
    if override is not None and override.provider_policy_url is not None:
        return override.provider_policy_url
    return PROVIDERS[provider_slug].provider_policy_url
