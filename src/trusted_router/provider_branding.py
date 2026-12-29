"""Local provider branding used by public catalog and SEO pages.

Logos are vendored under ``static/provider-logos`` so public pages never make
third-party image requests. The homepage URLs are informational and are kept
separate from provider policy sources in the catalog.
"""

from __future__ import annotations

from dataclasses import dataclass

from trusted_router.catalog_usage_policy import ABLITERATE_ESTIMATED_USAGE_NOTICE


@dataclass(frozen=True)
class ProviderBrand:
    homepage_url: str
    description: str = ""
    company_details: tuple[tuple[str, str], ...] = ()
    resources: tuple[tuple[str, str], ...] = ()


PROVIDER_BRANDS: dict[str, ProviderBrand] = {
    "fortanix": ProviderBrand(
        "https://www.fortanix.com/",
        description="GLM 5.3 Flash with managed-route ZDR and operator-declared Santa Clara inference.",
    ),
    "abliteration": ProviderBrand(
        "https://abliteration.ai/",
        description="Chat, vision and reasoning models with cached-input pricing. Separate from Abliterate.ai.",
        resources=(("API documentation", "https://docs.abliteration.ai/"),
                   ("Pricing", "https://abliteration.ai/pricing"),
                   ("Data handling", "https://abliteration.ai/data-handling")),
    ),
    "abliterate": ProviderBrand(
        "https://abliterate.ai/",
        description=("OpenAI-compatible chat and research models. " + ABLITERATE_ESTIMATED_USAGE_NOTICE),
        resources=(("API and pricing", "https://abliterate.ai/docs"), ("Service terms", "https://abliterate.ai/terms")),
    ),
    "aion-labs": ProviderBrand("https://www.aionlabs.ai/"),
    "akashml": ProviderBrand("https://akashml.com/"),
    "amazon-bedrock": ProviderBrand(
        "https://aws.amazon.com/bedrock/",
        description="Amazon Bedrock's regional OpenAI-compatible Mantle API. Credits routes use standard-tier pricing in US East (N. Virginia).",
        resources=(
            ("API documentation", "https://docs.aws.amazon.com/bedrock/latest/userguide/endpoints.html"),
            ("Pricing", "https://aws.amazon.com/bedrock/pricing/"),
            ("Data protection", "https://docs.aws.amazon.com/bedrock/latest/userguide/data-protection.html"),
        ),
    ),
    "arcee": ProviderBrand("https://www.arcee.ai/"),
    "baidu": ProviderBrand("https://intl.cloud.baidu.com/en/product/qianfan.html"),
    "byteplus": ProviderBrand("https://www.byteplus.com/en/product/modelark"),
    "inception": ProviderBrand("https://www.inceptionlabs.ai/"),
    "io-net": ProviderBrand(
        "https://io.net",
        description=(
            "IO Intelligence is io.net's OpenAI-compatible inference API for "
            "open-weight models, with streaming chat completions and an "
            "authenticated model and pricing catalog."
        ),
        # September 28, 2026 marketplace submission. Keep operational contacts,
        # signer details and phone numbers out of public metadata.
        company_details=(
            ("Legal entity", "io.net, Inc.; Delaware corporation, USA"),
            ("Brand", "io.net"),
            ("Registered address", "1209 N Orange Street, Wilmington, DE 19801, USA"),
            ("Operating address", "2041 N Alta Vista Ave, West Hollywood, CA 90046, USA"),
            ("EIN", "99-2468828"),
            ("Company registration and DUNS", "Available on request; identifiers not supplied."),
            ("CEO", "Gaurav Sharma"),
            ("Ownership", "Privately held"),
            ("Compliance", "SOC 2 reported by the provider and listed in its trust center; audit report not reviewed."),
            ("DPA and subprocessors", "Available on request; documents not yet reviewed."),
            ("API", "Bearer-authenticated, OpenAI-compatible streaming chat completions."),
            ("Pricing", "Input, output and cached-input token prices refresh hourly from the authenticated model catalog. Only priced, admitted routes are listed."),
            ("Rate limits", "Provider reports HTTP 429 for rate limits and 503 for overload. Partner limit exemptions require account-specific onboarding confirmation."),
            ("Provider checker", "Report pending; this submission is not a Provider Reliability Contract v2 conformance result."),
            ("Information reviewed", "September 28, 2026. Company and inference declarations supplied by io.net; public policy and trust-center evidence reviewed separately."),
        ),
        resources=(
            ("API catalog (authentication required)", "https://api.intelligence.io.solutions/api/v1/models"),
            ("Model catalog documentation", "https://io.net/docs/reference/ai-models/get-models-list"),
            ("Chat completions documentation", "https://io.net/docs/reference/ai-models/create-chat-completion"),
            ("Privacy policy", "https://io.net/privacy"),
            ("Terms of service", "https://io.net/terms"),
            ("Trust center", "https://trust.io.net"),
        ),
    ),
    "jina": ProviderBrand("https://jina.ai/"),
    "krea": ProviderBrand("https://www.krea.ai/"),
    "elevenlabs": ProviderBrand("https://elevenlabs.io/"),
    "fish-audio": ProviderBrand("https://fish.audio/"),
    "google-cloud-speech": ProviderBrand("https://cloud.google.com/speech-to-text"),
    "liquid": ProviderBrand("https://www.liquid.ai/"),
    "particle": ProviderBrand("https://particle.ai/"),
    "primalabs": ProviderBrand("https://primalabs.ai/"),
    "mancer": ProviderBrand("https://mancer.tech/"),
    "modal": ProviderBrand("https://modal.com/"),
    "nextbit": ProviderBrand("https://nextbit256.com/"),
    "nextbit-eu": ProviderBrand("https://nextbit256.com/"),
    "perceptron": ProviderBrand("https://perceptron.cloud/"),
    "perceptron-inc": ProviderBrand("https://www.perceptron.inc/"),
    "perplexity": ProviderBrand("https://www.perplexity.ai/"),
    "reka": ProviderBrand("https://www.reka.ai/"),
    "riverflow": ProviderBrand("https://www.riverflow.ai/"),
    "sail-research": ProviderBrand("https://www.sailresearch.com/"),
    "sakana": ProviderBrand("https://sakana.ai/"),
    "sambanova": ProviderBrand("https://sambanova.ai/"),
    "scaleway": ProviderBrand("https://www.scaleway.com/"),
    "regolo": ProviderBrand("https://regolo.ai/"),
    "lyceum": ProviderBrand("https://lyceum.technology/"),
    "hixtube": ProviderBrand("https://hixtube.com/"),
    "greenference": ProviderBrand("https://greenference.com/"),
    "hetzner": ProviderBrand("https://www.hetzner.com/ai/inference-api/"),
    "lithosai": ProviderBrand("https://www.lithosai.com/"),
    "heabsy": ProviderBrand("https://heabsy.com/", resources=(("Models and pricing", "https://heabsy.com/models"),)),
    "lebrel": ProviderBrand("https://lebrel.ai/", resources=(("Pricing", "https://lebrel.ai/pricing"),)),
    "openuncensored": ProviderBrand("https://openuncensored.com/", resources=(("Routing", "https://openuncensored.com/docs#routing"),)),
    "refuseless": ProviderBrand("https://refuseless.com/", resources=(("Trust", "https://refuseless.com/trust"),)),
    "river": ProviderBrand(
        "https://river.ai/",
        description="OpenAI-compatible inference for open-weight chat, reasoning, tool-calling and multimodal models.",
        resources=(("Console", "https://console.river.ai/"),
                   ("Public pricing API", "https://console.river.ai/api/public/pricing"),
                   ("API terms", "https://console.river.ai/terms"),
                   ("Service status", "https://status.river.ai/")),
    ),
    "subquadratic": ProviderBrand(
        "https://subq.ai/",
        description="Long-context SubQ Savant reasoning models and SubQ Snap decision models.",
        resources=(("Models and pricing", "https://docs.subq.ai/using-the-api/models/"),
                   ("Data retention", "https://docs.subq.ai/using-the-api/data-retention/"),
                   ("Decisions API", "https://docs.subq.ai/endpoints/decisions-api/"),
                   ("Rate limits", "https://docs.subq.ai/using-the-api/rate-limits/")),
    ),
    "doubleword": ProviderBrand(
        "https://doubleword.ai/",
        resources=(("Realtime API", "https://docs.doubleword.ai/inference-api/realtime-inference"),
                   ("Terms of service", "https://doubleword.ai/terms-of-service/")),
    ),
    "general-reasoning": ProviderBrand(
        "https://www.gr.inc/",
        description="General Reasoning builds point-in-time language models for testing forecasts against historical outcomes.",
        resources=(("Relic release and pricing", "https://www.gr.inc/releases/relic"),
                   ("API platform", "https://platform.gr.inc/")),
    ),
    "lyber": ProviderBrand(
        "https://www.lyber.ai/",
        resources=(("API documentation", "https://www.lyber.ai/docs/"),
                   ("Terms of service", "https://www.lyber.ai/terms/")),
    ),
    "stealth": ProviderBrand(
        "https://trustedrouter.com/models/stealth/eliza-quark",
        description="Eliza Quark is a provider-sponsored Open preview. Text chat and streaming are free.",
    ),
    "negbeta": ProviderBrand(
        "https://negbeta.com/",
        description=(
            "OpenAI-compatible inference on Negbeta's own serving stack. "
            "TrustedRouter's managed key has a provider-declared EU scope."
        ),
        resources=(("API documentation", "https://inference.negbeta.com/docs"),
                   ("Data handling", "https://negbeta.com/inference/data-policy/"),
                   ("Privacy policy", "https://negbeta.com/inference/privacy/")),
    ),
    "muna": ProviderBrand(
        "https://muna.ai/",
        description="Open-weight chat, vision and reasoning models served on Muna's own inference stack.",
        resources=(("API documentation", "https://docs.muna.ai/"),
                   ("Models and pricing", "https://inference.muna.ai/integrations/trustedrouter/catalog"),
                   ("Retention policy and exceptions", "https://muna.ai/zdr"),
                   ("Data processing agreement", "https://muna.ai/dpa"),
                   ("Service status", "https://status.muna.ai/")),
    ),
    "coralbricks": ProviderBrand("https://www.coralbricks.ai/", resources=(
        ("API documentation", "https://www.coralbricks.ai/docs"),
        ("Privacy policy", "https://www.coralbricks.ai/privacy"),
        ("Trust center", "https://trust.coralbricks.ai/"),
        ("Pricing", "https://www.coralbricks.ai/pricing"),
    )),
    "boundless": ProviderBrand(
        "https://boundless.network/",
        description="OpenAI-compatible inference with model-specific input, output and cache-read pricing.",
        resources=(("Models and pricing", "https://inference.boundless.network/models"),
                   ("Service terms", "https://inference.boundless.network/terms")),
    ),
    "zro": ProviderBrand(
        "https://zro.moonmath.ai/",
        description="MoonMath's OpenAI-compatible inference service for open models.",
        resources=(("Models and pricing", "https://zro.moonmath.ai/docs/models"),
                   ("Data handling", "https://zro.moonmath.ai/docs/privacy")),
    ),
    "hyperbolic": ProviderBrand(
        "https://hyperbolic.ai/",
        description="Inference integration pending valid credentials and verified current pricing.",
        resources=(("Documentation", "https://hyperbolic.ai/docs/overview/overview"),),
    ),
    "decisionmodelsio": ProviderBrand(
        "https://decisionmodels.io/",
        description="Formerly System1 Models. Models use the decisionmodelsio namespace. The Global route uses the peer-to-peer tier.",
    ),
    "decisionmodelsio-eu": ProviderBrand(
        "https://decisionmodels.io/eu",
        description="Formerly System1 Models. Models use the decisionmodelsio-eu namespace. The EU route remains EU-only.",
    ),
    "privatemode": ProviderBrand("https://www.privatemode.ai/"),
    "maple": ProviderBrand(
        "https://maple.ai/",
        description=(
            "Encrypted inference using Maple Transport V2 inside TrustedRouter's "
            "measured gateway. The dedicated uncensored DeepSeek checkpoint is "
            "separate from stock DeepSeek."
        ),
        resources=(
            ("API documentation", "https://maple.ai/docs/proxy/api"),
            ("Models", "https://maple.ai/docs/proxy/models"),
            ("Pricing", "https://maple.ai/pricing"),
            ("Privacy policy", "https://maple.ai/privacy"),
            ("Service status", "https://maple.ai/status"),
            ("Reviewed dedicated workload", "https://github.com/MaplePrivacyLabs/inference-deepseek-uncensored/tree/76a8e5fdaa7dbade1640025829ba0bfeae7a3495"),
        ),
    ),
    "upstage": ProviderBrand("https://www.upstage.ai/"),
    "alibaba": ProviderBrand("https://www.alibabacloud.com/"),
    "anthropic": ProviderBrand("https://www.anthropic.com/"),
    "atlas-cloud": ProviderBrand("https://www.atlascloud.ai/"),
    "azure": ProviderBrand("https://azure.microsoft.com/en-us/products/ai-foundry/"),
    "baseten": ProviderBrand("https://www.baseten.co/"),
    "bfl": ProviderBrand("https://bfl.ai/"),
    "cerebras": ProviderBrand("https://www.cerebras.ai/"),
    "chutes": ProviderBrand("https://chutes.ai/"),
    "cloudflare-workers-ai": ProviderBrand(
        "https://www.cloudflare.com/developer-platform/products/workers-ai/"
    ),
    "cohere": ProviderBrand("https://cohere.com/"),
    "crusoe": ProviderBrand("https://www.crusoe.ai/"),
    "deepinfra": ProviderBrand("https://deepinfra.com/"),
    "deepseek": ProviderBrand("https://www.deepseek.com/"),
    "darkbloom": ProviderBrand("https://darkbloom.dev/"),
    "digitalocean": ProviderBrand("https://www.digitalocean.com/products/gradient-ai-platform"),
    "engy": ProviderBrand("https://engy.ai/"),
    "fal": ProviderBrand("https://fal.ai/"),
    "featherless": ProviderBrand("https://featherless.ai/"),
    "databricks": ProviderBrand("https://www.databricks.com/"),
    "decart": ProviderBrand("https://decart.ai/"),
    "fireworks": ProviderBrand("https://fireworks.ai/"),
    "friendli": ProviderBrand("https://friendli.ai/"),
    "gmi": ProviderBrand("https://www.gmicloud.ai/"),
    "google-ai-studio": ProviderBrand("https://ai.google.dev/"),
    "google-vertex": ProviderBrand("https://cloud.google.com/vertex-ai"),
    "grok": ProviderBrand("https://x.ai/"),
    "huggingface": ProviderBrand("https://huggingface.co/"),
    "inceptron": ProviderBrand("https://www.inceptron.io/"),
    "kimi": ProviderBrand("https://www.kimi.com/"),
    "kling": ProviderBrand("https://kling.ai/"),
    "lightning": ProviderBrand("https://lightning.ai/"),
    "ltx": ProviderBrand("https://ltx.io/"),
    "makora": ProviderBrand("https://www.makora.com/"),
    "meta": ProviderBrand("https://www.meta.com/"),
    "minimax": ProviderBrand("https://www.minimax.io/"),
    "mistral": ProviderBrand("https://mistral.ai/"),
    "morph": ProviderBrand("https://www.morphllm.com/"),
    "nebius": ProviderBrand("https://nebius.com/ai-studio"),
    "neurometric": ProviderBrand("https://www.neurometric.ai/"),
    "nvidia-nim": ProviderBrand("https://build.nvidia.com/"),
    "novita": ProviderBrand("https://novita.ai/"),
    "nscale": ProviderBrand("https://www.nscale.com/"),
    "confidential-ai": ProviderBrand("https://confidential.ai/"),
    "scaledown": ProviderBrand("https://scaledown.ai/"),
    "near-ai": ProviderBrand(
        "https://near.ai/",
        resources=(
            ("GLM 5.3 Flash Private TEE route", "https://near.ai/models/z-ai/glm-5.3-flash"),
            ("Private inference and retention", "https://near.ai/sovereign-compute"),
            ("Cloud Terms: route-specific privacy (section 7.2)", "https://near.ai/terms-of-service"),
            ("Privacy policy: Cloud website and account data", "https://near.ai/privacy-policy"),
            ("Customer Data Processing Agreement", "https://near.ai/near-ai-data-processing-agreement-for-customers"),
            ("Gateway and worker verification", "https://docs.near.ai/cloud/verification"),
        ),
    ),
    "openai": ProviderBrand("https://openai.com/"),
    "ovhcloud": ProviderBrand("https://www.ovhcloud.com/"),
    "parasail": ProviderBrand("https://www.parasail.io/"),
    "pearl": ProviderBrand("https://pearlresearch.ai/"),
    "phala": ProviderBrand("https://phala.network/"),
    "poolside": ProviderBrand("https://poolside.ai/"),
    "runway": ProviderBrand("https://runwayml.com/"),
    "recraft": ProviderBrand("https://www.recraft.ai/"),
    "relace": ProviderBrand("https://relace.ai/"),
    "siliconflow": ProviderBrand("https://www.siliconflow.com/"),
    "streamlake": ProviderBrand("https://www.streamlake.ai/"),
    "stepfun": ProviderBrand("https://www.stepfun.com/"),
    "telnyx": ProviderBrand(
        "https://telnyx.com/products/inference",
        description=(
            "Telnyx Inference serves OpenAI-compatible chat completions on "
            "Telnyx-owned GPUs. Marketplace routes include Telnyx-hosted models "
            "only, not its third-party BYOK passthrough catalog."
        ),
        # Company information supplied in Telnyx's marketplace application.
        # Operational contacts and personal phone numbers are not public metadata.
        company_details=(
            ("Legal entity", "Telnyx LLC; Illinois, USA limited liability company"),
            ("Headquarters", "Austin, Texas, USA"),
            ("Registered and operating address", "600 Congress Ave, Floor 14, Austin, TX 78701, USA"),
            ("DUNS", "966115342"),
            ("EIN", "27-0273220"),
            ("CEO", "David Casem"),
            ("API", "OpenAI-compatible chat completions, streaming, tools, structured output and reasoning content on supported models."),
            ("Catalog", "Authenticated native OpenAI catalog; not yet a Provider Reliability Contract v2 declaration."),
            ("Pricing", "Input, output and cached-input rates refresh hourly from Telnyx's authenticated APIs. Listed routes use default service-tier prices; priority and flex tiers are not enabled through TrustedRouter."),
            ("Policy precedence", "For Personal Data, DPA 12.1 gives precedence to the SCCs and UK Addendum, then the DPA, then the AI Addendum, then the remaining Agreement. Scope and exceptions remain governed by those documents."),
            ("Policy reviewed", "September 22, 2026. Published endpoint-specific ZDR and DPA v3.0; provider statements, not hardware-attested guarantees."),
        ),
        resources=(
            ("API catalog", "https://api.telnyx.com/v2/ai/openai/models"),
            ("Inference pricing", "https://telnyx.com/pricing/inference-api"),
            ("Machine-readable pricing", "https://api.telnyx.com/v2/pricing/products/inference"),
            ("Content retention policy", "https://telnyx.com/privacy-policy"),
            ("Inference retention and endpoint scope", "https://developers.telnyx.com/docs/inference/data-residency"),
            ("Data locality", "https://developers.telnyx.com/docs/account-setup/data-locality"),
            ("Terms of service", "https://telnyx.com/terms-and-conditions-of-service"),
            ("DPA: training and precedence", "https://telnyx.com/legal/data-processing-addendum"),
            ("Subprocessors", "https://telnyx.com/legal/subprocessors"),
            ("Trust center and compliance reports", "https://trust.telnyx.com/"),
            ("Service status", "https://status.telnyx.com"),
            ("Support", "https://support.telnyx.com"),
        ),
    ),
    "tencent": ProviderBrand("https://www.tencentcloud.com/products/tokenhub"),
    "thinkingmachines": ProviderBrand("https://thinkingmachines.ai/"),
    "telluvian": ProviderBrand("https://telluvian.ai/"),
    "tinfoil": ProviderBrand("https://tinfoil.sh/"),
    "together": ProviderBrand("https://www.together.ai/"),
    "trustedrouter": ProviderBrand("https://trustedrouter.com/"),
    "typesafe": ProviderBrand("https://typesafe.ai/"),
    "venice": ProviderBrand("https://venice.ai/"),
    "voyage": ProviderBrand("https://www.voyageai.com/"),
    "vultr": ProviderBrand("https://www.vultr.com/"),
    "wafer": ProviderBrand("https://wafer.ai/"),
    "wandb": ProviderBrand("https://www.coreweave.com/",
                           resources=(("Serverless Inference", "https://docs.coreweave.com/products/inference/serverless"),)),
    "xiaomi": ProviderBrand("https://www.mi.com/"),
    "zai": ProviderBrand("https://z.ai/"),
    "zero-g": ProviderBrand("https://0g.ai/"),
}


def provider_logo_url(provider_slug: str) -> str:
    """Return a local logo URL, with a local fallback for unknown sample rows."""
    if provider_slug in PROVIDER_BRANDS:
        return f"/static/provider-logos/{provider_slug}.png"
    return "/static/favicon.svg"


def provider_homepage_url(provider_slug: str) -> str | None:
    brand = PROVIDER_BRANDS.get(provider_slug)
    return brand.homepage_url if brand else None


def provider_og_image_url(provider_slug: str) -> str:
    """Return the static provider card path used by Open Graph and Twitter."""
    return f"/static/og/providers/{provider_slug}.png"
