"""Pinned provider contract identifiers shared by runtime and refresh code."""

import re

from trusted_router import tencent_media

PEANUT_ID = "hixtube/peanut"
PEANUT_NATIVE = "vertex-0.6-15m-instruct-q4-0"
PEANUT_ENDPOINT = f"{PEANUT_ID}@trustedrouter/prepaid"
WALNUT_ID = "hixtube/walnut"
WALNUT_NATIVE = "nkthebass/tinybrainbot-53m-a9m-hybrid-instruct-pure-q4-0"
WALNUT_ENDPOINT = f"{WALNUT_ID}@trustedrouter/prepaid"
LOCAL_GATEWAY_MODELS = {
    PEANUT_ID: (PEANUT_NATIVE, PEANUT_ENDPOINT),
    WALNUT_ID: (WALNUT_NATIVE, WALNUT_ENDPOINT),
}

DEEPSEEK_FLASH_1214 = "deepseek/deepseek-v4.1-flash-1214"
TINFOIL_FLASH_1214_NATIVE = "deepseek-v4-1-flash-1214"
MAPLE_FLASH_1214_NATIVE_ID = "deepseek-v4-1-flash-1214"
MAPLE_UNCENSORED_1214_MODEL_ID = "benthecarman/deepseek-v4.1-flash-1214-uncensored"
MAPLE_UNCENSORED_1214_NATIVE_ID = "deepseek-v4-1-flash-1214-uncensored"
MAPLE_MODEL_ID = "dealignai/deepseek-v4.1-flash-1017-uncensored"
MAPLE_NATIVE_ID = "deepseek-v4-1-flash-1017-uncensored"
MAPLE_ERGO_MODEL_ID = "amazon/ergo"
MAPLE_ERGO_NATIVE_ID = "ergo"
MAPLE_INKLING_MODEL_ID = "benthecarman/inkling-2-small-uncensored"
MAPLE_INKLING_NATIVE_ID = "inkling-2-small-uncensored"
MAPLE_NATIVE_IDS = {
    MAPLE_MODEL_ID: MAPLE_NATIVE_ID, MAPLE_ERGO_MODEL_ID: MAPLE_ERGO_NATIVE_ID,
    MAPLE_INKLING_MODEL_ID: MAPLE_INKLING_NATIVE_ID,
    DEEPSEEK_FLASH_1214: MAPLE_FLASH_1214_NATIVE_ID,
    MAPLE_UNCENSORED_1214_MODEL_ID: MAPLE_UNCENSORED_1214_NATIVE_ID,
}
BASETEN_SYSTEMONE_PREFIX = "decision-models/"
BASETEN_SYSTEMONE_HOLD_REASON = "systemone-adapter-not-implemented"
CONFIDENTIAL_AI_MODEL = "deepseek/deepseek-v4.1-flash-1017"
CONFIDENTIAL_AI_NATIVE = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
CONFIDENTIAL_AI_RETIRED_MODEL_IDS = frozenset({
    "deepseek/deepseek-v4-flash-0731", "deepseek/deepseek-v4.1-flash",
})
MAKORA_NON_CHAT_MODEL_IDS = frozenset({
    "cloudflare/clef-flash", "perplexity-ai/pplx-decider-v1.2",
})
# The Transport V2 helper and cloud-local key must be verified in each fleet
# before its region is admitted. Unknown regions remain unavailable.
MAPLE_GATEWAY_REGIONS: frozenset[str] = frozenset({
    "us-central1", "us-east4", "europe-west4", "us-west1",
    "aws-eu-west-1", "aws-eu-west-3", "azure-uaenorth", "azure-australiaeast",
})
# Separate release and worker; never inherit DeepSeek's qualified regions.
MAPLE_ERGO_GATEWAY_REGIONS: frozenset[str] = frozenset({
    "us-central1", "us-east4", "europe-west4", "us-west1",
})
# Dedicated i02 route only; stock Inkling is a different upstream.
MAPLE_INKLING_GATEWAY_REGIONS: frozenset[str] = frozenset({
    "us-central1", "us-east4", "europe-west4", "us-west1",
})


# Independent release evidence for i03 (stock) and i04 (uncensored).
MAPLE_FLASH_1214_GATEWAY_REGIONS = frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
MAPLE_UNCENSORED_1214_GATEWAY_REGIONS = frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})


def maple_gateway_regions(model_id: str) -> frozenset[str]:
    if model_id == DEEPSEEK_FLASH_1214:
        return MAPLE_FLASH_1214_GATEWAY_REGIONS
    if model_id == MAPLE_UNCENSORED_1214_MODEL_ID:
        return MAPLE_UNCENSORED_1214_GATEWAY_REGIONS
    if model_id == MAPLE_MODEL_ID:
        return MAPLE_GATEWAY_REGIONS
    if model_id == MAPLE_ERGO_MODEL_ID:
        return MAPLE_ERGO_GATEWAY_REGIONS
    if model_id == MAPLE_INKLING_MODEL_ID:
        return MAPLE_INKLING_GATEWAY_REGIONS
    return frozenset()


def maple_managed_endpoint(model_id: str, native_id: str | None, usage_type: str) -> bool:
    return native_id is not None and MAPLE_NATIVE_IDS.get(model_id) == native_id and usage_type == "Credits"

# AWS BootstrapData.Region and Azure QUILL_AZURE_REGION carry native names.
# These are alternate wire names for reviewed fleets, not additional locations.
_NATIVE_GATEWAY_ORIGINS = {
    "aws-eu-west-1": "eu-west-1",
    "aws-eu-west-3": "eu-west-3",
    "azure-uaenorth": "uaenorth",
    "azure-australiaeast": "australiaeast",
}


def qualified_gateway_origin_names(regions: frozenset[str]) -> frozenset[str]:
    """Admit a native wire name only while its exact fleet remains qualified."""
    return regions | frozenset(
        native for fleet, native in _NATIVE_GATEWAY_ORIGINS.items() if fleet in regions
    )

ARCEE_FLASH_1017_MODEL_ID = "deepseek/deepseek-v4.1-flash-1017"
SAKANA_FUGU_MODEL_ID = "sakana-ai/fugu-ultra-v1.1"
SAKANA_NAMAZU_MODEL_ID = "sakana-ai/sakana-namazu-v1.0"
SAKANA_NAMAZU_ROUTE_HOLD_REASON = "provider-geographic-restriction"
NEXTBIT_UNSLOPNEMO_MODEL_ID = "thedrummer/unslopnemo-12b-v4.1"
NEXTBIT_UNSLOPNEMO_HOLD_REASON = "provider-alias-unavailable"
CHUTES_UNAVAILABLE_MODEL_IDS = frozenset({
    # November 21, 2026: listed but repeatedly failed with HTTP 502 (#2835).
    "qwen/qwen3.5-397b-a17b",
    "qwen/qwen3.5-27b",
    # December 12: absent from the TEE inventory and still returning 502
    # on production probes (QUILL-ROUTER-GC). Unrelated price spikes keep
    # the old inventory in place. Lift only after verified live recovery.
    "deepseek/deepseek-v3.2",
    "deepseek/deepseek-v4-flash-0731",
    "moonshotai/kimi-k2.6",
    # December 17, 2026, 18:37 UTC: HTTP 502 to every customer request and
    # probe since its timed hold lifted, while Chutes still lists it as
    # running (QUILL-ROUTER-PJ, -P2). No other host serves it.
    "dealignai/glm-5.3-flash-uncensored",
    # December 28, 2026: Chutes has switched this deployment off (its public
    # /chutes/ID says disabled, with no instances) and still lists the model
    # with a price, so each timed hold lifted onto a route that answers 404
    # (QUILL-ROUTER-R7). Other hosts serve it. Lift once that page says it is
    # enabled with an active instance and a paid canary passes.
    "moonshotai/kimi-k3",
})
NEXTBIT_UNAVAILABLE_MODEL_IDS = frozenset({
    NEXTBIT_UNSLOPNEMO_MODEL_ID,
    # October 22: absent from /models and direct authenticated chat returns
    # HTTP 400 "Model alias ... not found or not default". Require recovery
    # evidence before a stale catalog or hourly refresh can restore routing.
    "undi95/remm-slerp-l2-13b",
    "sao10k/l3.3-70b-euryale-v2.3",
})
STREAMLAKE_KIMI_K2_0905_MODEL_ID = "moonshotai/kimi-k2-instruct-0905"
STREAMLAKE_KIMI_K2_0905_HOLD_REASON = "provider-model-not-found"
PEARL_GEMMA_4_31B_MODEL_ID = "google/gemma-4-31b-it"
PEARL_GEMMA_4_31B_HOLD_REASON = "provider-model-not-found"
MAKORA_MUSE_SPARK_OPEN_816B_MODEL_ID = "meta-models/muse-spark-open-816b-a42b-nvfp4"
MAKORA_MUSE_SPARK_OPEN_816B_HOLD_REASON = "provider-model-not-found"
GROK_IMAGINE_VIDEO_MODEL_ID = "x-ai/grok-imagine-video"
GROK_IMAGINE_VIDEO_HOLD_REASON = "provider-access-unavailable"
THIRD_PARTY_PASSTHROUGH_HOLD_REASON = "third-party-passthrough-disabled"
# These providers also advertise third-party API wrappers. Only their native
# hosted namespaces may route here; the original providers serve passthroughs.
_NATIVE_HOSTED_MODEL_PREFIXES = {
    "lightning": "lightning-ai/",
    "cloudflare-workers-ai": "@cf/",
}
_NATIVE_HOSTED_MODEL_EXCEPTIONS = frozenset({
    # Reviewed Workers AI early-access deployment, before model-search listing.
    ("cloudflare-workers-ai", "moonshotai/kimi-k3"),
})
# Hold a provider's prepaid routes when its operator key is rejected, e.g.
# {"crusoe": "operator-credential-rejected"}. Catalog discovery can succeed
# without validating inference credentials, so clear a hold only after a
# paid-path canary with the replacement key. Holds never affect a customer's
# own BYOK credentials. Crusoe (held October 3) was cleared on October 5 after
# its replacement key passed paid-path canaries. Phala (held December 16) was
# cleared on December 17 after its replacement key passed chat and embeddings.
# Inceptron (held December 18) was cleared on December 19 after its replacement
# key passed streamed chat on every model it lists. W&B, now CoreWeave Forge
# (held December 19), was cleared on December 21 with a CoreWeave key.
PREPAID_PROVIDER_HOLD_REASONS: dict[str, str] = {
    # Global access ends 2027-01-16 23:00 UTC. Preserve the old settlement
    # tariffs during cutover, but never admit Global, even on a stale feed.
    "decisionmodelsio": "migrated-to-decisionmodelsio-eu",
    # November 6: direct API HTTP 429 / code 1102, "Account balance not
    # enough". Joseph requested the managed route stay unavailable. Clear
    # only after funding and a successful paid-path recovery canary.
    "kling": "operator-credit-exhausted",
    # November 19: every zro route had been refused for about 20 hours with
    # provider out-of-funds errors, even after a top-up (Sentry
    # QUILL-ROUTER-HG/HJ/HM/HN). Joseph disabled the provider. zro is
    # prepaid-only, so this holds every route and its route-health probes.
    # Adapter, manifest and secrets are kept; delete this line to re-enable
    # after funding and a successful paid-path recovery canary.
    "zro": "operator-credit-exhausted",
    # Sonar is now reformulated as Agent API calls. Its reported input/search
    # costs no longer reconcile with the old fixed-fee catalog contract.
    # Keep managed billing dark until a reviewed adapter accounts for them.
    # https://docs.perplexity.ai/docs/agent-api/migrate-from-sonar/overview
    "perplexity": "billing-contract-unverified",
    # November 29-30, 2026: every Muna route is refused with HTTP 429
    # rate_limit_error on every probe, hourly for at least a day (Sentry
    # QUILL-ROUTER-M3, -FX, -HZ). Route health does not hold a provider-wide
    # failure one route at a time, so prepaid traffic is held here. To lift:
    # confirm the account's limits with Muna, pass a paid-path recovery
    # canary, and delete this line.
    "muna": "provider-access-unavailable",
    # December 29, 2026: Inception shut down the Mercury API after December 28
    # (https://docs.inceptionlabs.ai/support/wind-down.md), and every chat
    # request answers 401. This hold stopped new requests, and earlier ones
    # settled, before its models were removed.
    "inception": "provider-access-unavailable",
}
# Lightning revoked platform access during its October 16 security incident.
# This applies to both managed and customer keys. Require reviewed recovery,
# including fresh credentials and canaries, before removing the hold.
# https://lightning.ai/ (October 2026 Security Incident notice)
PROVIDER_INCIDENT_HOLD_REASONS = {"lightning": "provider-security-incident"}
OPERATOR_HELD_PROVIDER_MODELS = frozenset(
    {
        # QUILL-ROUTER-PG: Nebius lists this ID, with a price, but has answered
        # every chat request for it with HTTP 404 "model does not exist" since
        # it was listed on December 14, 2026, including after its timed hold
        # lifted on December 18. Require a successful canary on this exact ID.
        # Other hosts serve the model, and Nebius's other models work.
        ("nebius", "minimax/minimax-m3.1-flash"),
        # QUILL-ROUTER-R6: Fireworks lists GLM 5.3 Spot, with a price, but has
        # answered every request for it with HTTP 404 "Model not found" since
        # December 21, 2026, under its router and its model name. It worked
        # until December 20. Require a successful canary on this exact ID. No
        # other host has this half-price tier; Fireworks's own GLM 5.3 works.
        ("fireworks", "z-ai/glm-5.3-spot"),
        # NVIDIA publishes no price for its hosted models, so the price reader
        # books a $2 / $10 per million placeholder. Every request reserves
        # credit at its dearest candidate's price, and the other hosts of
        # these models ask under $1 per million output tokens, so NVIDIA's
        # route alone raised the output price reserved at least tenfold
        # (threefold for trustedrouter/auto, through GLM 5.3 Flash). Held on
        # December 27, 2026. To lift: a real price. The models that only
        # NVIDIA hosts here stay on sale.
        ("nvidia-nim", "z-ai/glm-5.3-flash"),
        ("nvidia-nim", "qwen/qwen4-35b-a3b"),
        ("nvidia-nim", "thinkingmachines/inkling-2-mini"),
        ("nvidia-nim", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
        ("nvidia-nim", "nvidia/nemotron-3.5-lightning-30b-a3b"),
        # QUILL-ROUTER-PD: Atlas still lists this ID but rejects minimal JSON
        # and streaming chat with HTTP 400, even without temperature. Require
        # both canaries on this exact ID before restoring it. Other hosts and
        # Atlas's other Qwen sizes are unaffected.
        ("atlas-cloud", "qwen/qwen3.5-122b-a10b"),
        # QUILL-ROUTER-PV: Atlas lists GLM 5V Turbo, with a price, but answers
        # every request for it with HTTP 400 "invalid request params": text,
        # image, streaming, with or without max_tokens (December 19, 2026). No
        # probe or customer request has succeeded since at least November 8.
        # Require a successful canary on this exact ID. SiliconFlow, Venice
        # and Z.ai serve the model.
        ("atlas-cloud", "z-ai/glm-5v-turbo"),
        # December 19, 2026: Featherless answers every request for these two
        # with "model_not_deployed". Its status fields do not show it: Qwen3
        # 235B Thinking reads "active". Require a successful canary on the
        # exact ID. No other host serves either model.
        ("featherless", "qwen/qwen3-235b-a22b-thinking-2507"),
        ("featherless", "microsoft/phi-3.5-mini-instruct"),
        # QUILL-ROUTER-P8: the undated Particle route still returns 503 after
        # a timed hold. Require a successful canary on this exact ID. The
        # separately billed 1017 release works; never substitute it here.
        ("particle", "deepseek/deepseek-v4.1-flash"),
        # OpenAI publishes these weights but its hosted API does not serve
        # them. A customer key cannot turn publisher identity into a route.
        # Keep actual GPT-OSS hosts available for prepaid and BYOK requests.
        ("openai", "openai/gpt-oss-20b"),
        ("openai", "openai/gpt-oss-120b"),
        # QUILL-ROUTER-N7: both regions rejected the dated stream (20/20
        # probes, two timed holds). Require a successful pinned streaming
        # canary on this exact ID before lifting here and in arcee.py.
        ("arcee", ARCEE_FLASH_1017_MODEL_ID),
        ("sakana", SAKANA_NAMAZU_MODEL_ID),
        # A listed alias is not proof of serving availability. Require a
        # reviewed recovery before refresh can re-enable this route.
        *(("nextbit", model_id) for model_id in NEXTBIT_UNAVAILABLE_MODEL_IDS),
        # October 17: repeated production 404s reproduced directly as
        # model_not_found on the operator key; Kimi K2.6 succeeds on that key.
        # Public catalog/pricing still list this ID. Require a reviewed live
        # recovery before re-enabling; no official retirement date is known.
        ("streamlake", STREAMLAKE_KIMI_K2_0905_MODEL_ID),
        # October 28: authenticated inference returns 404 model_not_found for
        # the catalog's exact native ID. Discovery alone cannot restore it.
        ("pearl", PEARL_GEMMA_4_31B_MODEL_ID),
        # September 20: discovery admits these standard RedPill IDs, but the
        # enclave's reviewed Phala dispatch map does not. Keep them out of
        # routing until a reviewed adapter release, not an attestation bypass.
        ("phala", "z-ai/glm-5.3"),
        ("phala", "z-ai/glm-5.3-flash"),
        # November 11: Phala retired its confidential phala/glm-5.1 alias. It
        # is absent from Phala's public /v1/models, and every configured-route
        # probe since 01:00 UTC gets HTTP 404 "no route available for model
        # phala/glm-5.1" (Sentry QUILL-ROUTER-G5) while Phala serves its other
        # routes. Phala now lists only the upstream-author z-ai/glm-5.1
        # pass-through to Chutes. The gateway maps z-ai/glm-5.1 to the retired
        # alias, and an upstream-author Phala route needs a direct account
        # canary and a Standard privacy override before admission (see
        # quill-cloud-proxy phalaModelMap). Chutes serves GLM 5.1 directly.
        ("phala", "z-ai/glm-5.1"),
        # November 10: Makora still lists Muse Spark Open 816B NVFP4 in its
        # authenticated /v1/models feed, but every configured-route probe
        # since 18:00 UTC gets HTTP 404 "Model not available." for the exact
        # native ID while Makora serves its other models (Sentry
        # QUILL-ROUTER-G7). The 24-hour unserved-route hold expired on
        # November 14 and the route failed again. Discovery alone cannot
        # restore it; require a reviewed live recovery before re-enabling.
        ("makora", MAKORA_MUSE_SPARK_OPEN_816B_MODEL_ID),
        # November 20, 2026: every configured-route probe of Sail Research's
        # Gemma 4 12B has timed out since November 10 (Sentry
        # QUILL-ROUTER-G0), and two direct requests pinned to sail-research
        # hung for the full 90 s with no response, while its other routes
        # serve. Require a reviewed live recovery before re-enabling.
        ("sail-research", "google/gemma-4-12b-it"),
        # November 27-28, 2026: Phala answers HTTP 502 to every probe of GLM
        # OCR and GLM 5.3 Uncensored while its other routes serve (Sentry
        # QUILL-ROUTER-KH and -KV). Each was held by the price refresh as
        # provider-route-unserved for 24 h, failed again as soon as the hold
        # lifted, and is now on its second, 48 h hold (QUILL-ROUTER-KY and
        # -KZ, which ask for this). Require a reviewed live recovery before
        # re-enabling.
        ("phala", "z-ai/glm-ocr"),
        ("phala", "z-ai/glm-5.3-uncensored"),
        # November 25, 2026: held as GROK_IMAGINE_VIDEO_HOLD_REASON
        # (provider-access-unavailable). TR's xAI team turned on zero data
        # retention on November 2 (#2264). Under ZDR xAI stores no outputs, so
        # a video generation must name a caller-owned output.upload_url for
        # xAI to PUT the result to (https://docs.x.ai/developers/faq/security).
        # The gateway's xAI video adapter (quill-cloud-proxy
        # enclave-go/internal/video/xai.go) sends no output object and reads
        # xAI's hosted video.url, so every prepaid request is refused with
        # HTTP 400 naming output.upload_url. The daily video canary failed on
        # every grok day since ZDR (November 7, 15 and 25, Sentry
        # QUILL-ROUTER-F9) after passing on October 30. The request is
        # otherwise valid, and the model is neither renamed nor retired. This
        # is the model's only route, so it leaves the catalog. To lift: ship
        # TR-owned upload storage (a short-lived signed PUT URL per job, sent
        # as output.upload_url, with /content served from it) on every gateway
        # fleet, or move video to an xAI team without ZDR and narrow the grok
        # ZDR claim. Then delete this entry after a paid-path canary passes.
        ("grok", GROK_IMAGINE_VIDEO_MODEL_ID),
        *(("chutes", model_id) for model_id in CHUTES_UNAVAILABLE_MODEL_IDS),
    }
)
EXACT_GLOBAL_SETTLEMENT_PROVIDER_MODELS = frozenset(
    {
        ("sakana", SAKANA_FUGU_MODEL_ID),
    }
)

# TokenHub Singapore: five-minute cache writes at input price, one hour at 2x.
# Only the signed, exact native IDs with both rates verified may use this contract.
TENCENT_KIMI_CACHE_MODELS = {
    "kimi-k3.1-pro": "moonshotai/kimi-k3.1-pro",
    "kimi-k3.1-pro-highspeed": "moonshotai/kimi-k3.1-pro-highspeed",
}

TENCENT_KINFRA_TEXT = {"kinfra-text-embedding-0.6b": 1024, "kinfra-text-embedding-4b": 2560}
TENCENT_KINFRA_VL = {"kinfra-vl-embedding-2b": 2048, "kinfra-vl-embedding-8b": 4096}
TENCENT_KINFRA_DIMENSIONS = TENCENT_KINFRA_TEXT | TENCENT_KINFRA_VL

# Native task meters include provider-side preprocessing. Preserve the exact
# reported input count, and do not apply the generic output-token price floor.
INPUT_ONLY_PROVIDER_MODELS = frozenset(
    ("scaledown", f"scaledown/{task}")
    # Input-only refers to pricing: Toolcall still reports generated tokens.
    for task in ("compress", "summarize", "extract", "classify", "toolcall")
)
CLOUDFLARE_CLAIRIC_MODELS = frozenset({"cloudflare/clairic", "cloudflare/clairic-flash"})
INPUT_ONLY_PROVIDER_MODELS |= {("cloudflare-workers-ai", mid) for mid in CLOUDFLARE_CLAIRIC_MODELS}
EXACT_GLOBAL_SETTLEMENT_PROVIDER_MODELS |= INPUT_ONLY_PROVIDER_MODELS
# Chat routes that answer only their own task input, never a free-form prompt.
# The route probes send them the catalog's documented example input, and the
# tokens/second benchmark leaves them out. This is not a pricing class: Relace's
# apply model bills input and output tokens, but rejects anything that is not
# <code>...</code> and <update>...</update>.
TASK_INPUT_PROVIDER_MODELS = INPUT_ONLY_PROVIDER_MODELS | {("relace", "relace/relace-apply-3")}
# Zero upstream during the introduction; normal customer token floors apply.
RELIC_NATIVE = "relic-y2k-20b-chat"
RELIC_MODEL = f"general-reasoning/{RELIC_NATIVE}"
ONTON_NEURAL = "onton/ontology-neural"
STEALTH_RED_DOLPHIN = "stealth/red-dolphin"
STEALTH_ELIZA_QUARK = "stealth/eliza-quark"
ONTON_INTRO_MODELS = frozenset({"onton/ontology", ONTON_NEURAL})

# Both prices must be explicit zeros; onton_intro_price_is_valid rejects paid tariffs.
SPONSORED_PROVIDER_MODELS = frozenset({("stealth", STEALTH_ELIZA_QUARK)})
PASSTHROUGH_RETAIL_PROVIDER_MODELS = SPONSORED_PROVIDER_MODELS | frozenset(
    {
        ("scaledown", "scaledown/toolcall"),
        # Match the public Fugu price used by other router marketplaces while
        # preserving Sakana's exact first-party cost in its manifest.
        ("sakana", SAKANA_FUGU_MODEL_ID),
    }
)
UNSUPPORTED_GATEWAY_REGIONS_BY_PROVIDER_MODEL = {
    # Sakana's API terms exclude the EEA, UK, and Switzerland, and the provider
    # may enforce that boundary by source IP. The Europe gateway therefore
    # cannot authorize Fugu until Sakana expands its supported regions.
    ("sakana", SAKANA_FUGU_MODEL_ID): frozenset({"europe-west4"}),
    ("sakana", SAKANA_NAMAZU_MODEL_ID): frozenset({"europe-west4"}),
}
# QCP #535 must be verified on a gateway fleet before it can serve Bedrock.
# An upgraded GCP control plane may also authorize older AWS/Azure gateways.
BEDROCK_GATEWAY_REGIONS = frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
BEDROCK_RUNTIME_PROFILES = {
    "anthropic/claude-sonnet-5.6": "us.anthropic.claude-sonnet-5-6",
    "anthropic/claude-haiku-5.5": "us.anthropic.claude-haiku-5-5",
    "anthropic/claude-sonnet-5.5": "us.anthropic.claude-sonnet-5-5",
    "anthropic/claude-opus-5.5": "us.anthropic.claude-opus-5-5",
    "anthropic/claude-sonnet-5": "us.anthropic.claude-sonnet-5",
    "anthropic/claude-opus-4.8": "us.anthropic.claude-opus-4-8",
}
# Runtime dispatch needs QCP #630, included in the measured QCP #624 release.
# Keep this separate from the legacy Mantle adapter's GCP-only admission.
BEDROCK_RUNTIME_GATEWAY_REGIONS: frozenset[str] = frozenset({
    "us-central1", "us-east4", "europe-west4", "us-west1",
    "aws-eu-west-1", "aws-eu-west-3", "azure-uaenorth", "azure-australiaeast",
})
# QCP #1305 is required in addition to the original Runtime adapter.
BEDROCK_SONNET_56_GATEWAY_REGIONS = frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
# Clairic needs the native /ai/run adapter. Publish only after the GCP fleet
# rolls; older AWS/Azure gateways must not send extraction tasks to chat.
CLAIRIC_GATEWAY_REGIONS = frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
# Baseten's System One models, reviewed against its published contract
# (https://docs.baseten.co/reference/inference-api/system-one): POST
# /v1/systemone, input-only tariff in /models. They route only as decisions,
# never as chat. Any other decision-models/ ID remains held until reviewed.
BASETEN_SYSTEMONE_MODEL_IDS: frozenset[str] = frozenset({
    "decision-models/baseten-elephant-9b-latest",
    "decision-models/baseten-mammoth-27b-latest",
    "decision-models/baseten-joey-2b-latest",
    "decision-models/baseten-bison-latest",
    "decision-models/baseten-groundhog-latest",
})
# The gateway's Baseten System One adapter (quill-cloud-proxy) must be deployed
# to a fleet before it can serve these. Older gateways send hosted decisions to
# /evaluate, which Baseten does not serve.
BASETEN_SYSTEMONE_GATEWAY_REGIONS = frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
DREX_MAX_V2 = "nace-ai/drex-max-v2"
DREX_DECISIONS = frozenset({"nace-ai/drex-max", "nace-ai/drex-max-finance", DREX_MAX_V2})
NEMOTRON_DECISION = "nvidia/nemotron-3.5-decision-8b"
NEMOTRON_DECISION_NATIVE = "nvidia/NVIDIA-Nemotron-3.5-Decision-8B-NVFP4"
DEEPINFRA_DECISIONS = {**{mid: mid for mid in DREX_DECISIONS}, NEMOTRON_DECISION: NEMOTRON_DECISION_NATIVE}
SOLAR_DECISIONS = frozenset({"upstage/solar-decide", "upstage/solar-decide-flash"})
TINFOIL_DECISIONS = {
    "tinfoil/decision-small": "vllm-sr/d3-mini",
    "tinfoil/decision-medium": "vllm-sr/d3-flash",
    "tinfoil/decision-large": "vllm-sr/d3",
}
DECISION_MODELS_PROVIDERS = frozenset({"decisionmodelsio", "decisionmodelsio-eu"})
# QCP #1385 takes everything in this provider's namespace as a decision model.
# An older gateway knows only its s1- names and fails the others, and only the
# GCP fleet runs the newer one.
DECISION_MODELS_GATEWAY_REGIONS = frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
KEV_DECISION = "jaredpalmer/kev-4b"
KEV_NATIVE = "Kev-4B"
NEAR_SAGE2 = "levanto/sage2"
# QCP #1335 (5979cd74): NEAR System One is deployed only on the GCP fleet.
NEAR_SAGE2_REGIONS = frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
SUBQ_SNAP_NATIVE = "subq-snap-1.3"
SUBQ_SNAP_1_3 = f"subquadratic/{SUBQ_SNAP_NATIVE}"
SUBQ_MODELS = {
    "subq-savant-1.4": "subquadratic/subq-savant-1.4",
    "subq-savant-1.5": "subquadratic/subq-savant-1.5",
    SUBQ_SNAP_NATIVE: SUBQ_SNAP_1_3,
}
# Original editions have additional regression checks. They are not a serving allowlist.
OPEN_CHAT_EDITIONS = {
    "heabsy": "qwen38-unc",
    "lebrel": "lebrel/deepseek-v4.1-flash-uncensored",
    "openuncensored": "deepseek-v4.1-flash-1214-uncensored",
    "refuseless": "glm-5.3-flash-abliterated",
}


OPEN_CHAT_RELAYS = ("heabsy", "lyber", "venice", "abliteration-ai", "refuseless")


def open_edition_model(slug: str, native: str | None = None, *, relay: str = "") -> str:
    """Mirror the gateway's unambiguous public ID for a managed text route."""
    if slug not in OPEN_CHAT_EDITIONS:
        return ""
    native = OPEN_CHAT_EDITIONS[slug] if native is None else native
    parts = native.split("/")
    if len(parts) != (2 if slug == "lebrel" else 1) or any(
        not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,126}", part)
        or "--" in part or ".." in part or part.endswith("-") for part in parts
    ):
        return ""
    if relay:
        if slug != "openuncensored" or relay not in OPEN_CHAT_RELAYS:
            return ""
        return f"{slug}/{relay}--{native}"
    return f"{slug}/" + native.removeprefix(slug + "/").replace("/", "--")


RIVER_MODELS = {
    "GLM-5.3": "z-ai/glm-5.3",
    "zai-org/GLM-5.3-Flash": "z-ai/glm-5.3-flash",
    "zai-org/GLM-5.4": "z-ai/glm-5.4",
    "Qwen/Qwen3.8-27B-FP8": "qwen/qwen3.8-27b",
    "Qwen/Qwen4-35B-A3B-FP8": "qwen/qwen4-35b-a3b",
    "deepseek-ai/DeepSeek-V4.1-Flash": "deepseek/deepseek-v4.1-flash",
    "deepseek-ai/DeepSeek-V4.1-Flash-1017": "deepseek/deepseek-v4.1-flash-1017",
    "deepseek-ai/DeepSeek-V4.1-Flash-1214": DEEPSEEK_FLASH_1214,
    "moonshotai/Kimi-K3": "moonshotai/kimi-k3",
    "moonshotai/Kimi-K3.1-Pro": "moonshotai/kimi-k3.1-pro",
    "nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-NVFP4": "nvidia/nemotron-3.5-super-vl",
}
FIREWORKS_NATIVE_PROTOCOLS = {
    "qwen/qwen3-embedding-8b": ("accounts/fireworks/models/qwen3-embedding-8b", "embeddings"),
    "fireworks/qwen3-reranker-8b": ("accounts/fireworks/models/qwen3-reranker-8b", "rerank"),
    "fireworks/rune": ("accounts/fireworks/models/rune", "decide"),
}
SYSTEM_ONE_ROUTES = {
    "cloudflare/clef": ("cloudflare-workers-ai", "@cf/cloudflare/clef"),
    "cloudflare/clef-omni": ("cloudflare-workers-ai", "@cf/cloudflare/clef-omni"),
    "cloudflare/clef-2": ("cloudflare-workers-ai", "@cf/cloudflare/clef-2"),
    "fireworks/rune": ("fireworks", "accounts/fireworks/models/rune"),
    "microsoft/microsoft-decision-1.1": ("azure", "tr-decision-1-1"),
    **{mid: ("deepinfra", native) for mid, native in DEEPINFRA_DECISIONS.items()},
    **{mid: ("upstage", mid.removeprefix("upstage/")) for mid in SOLAR_DECISIONS},
    # Same single prepaid route contract. The gateway uses Tinfoil's native /decisions wire.
    **{mid: ("tinfoil", mid.removeprefix("tinfoil/")) for mid in TINFOIL_DECISIONS},
    KEV_DECISION: ("siliconflow", KEV_NATIVE),
    NEAR_SAGE2: ("near-ai", NEAR_SAGE2),
    SUBQ_SNAP_1_3: ("subquadratic", SUBQ_SNAP_NATIVE),
}
COHERE_COMMAND_NATIVE = frozenset({"command-r7b-12-2024", "command-r-08-2024", "command-r-plus-08-2024"})
DEEPINFRA_TTS_NATIVE = {
    "hexgrad/kokoro-82m": "hexgrad/Kokoro-82M",
    "canopylabs/orpheus-3b-0.1-ft": "canopylabs/orpheus-3b-0.1-ft",
    "sesame/csm-1b": "sesame/csm-1b",
    "resembleai/chatterbox-turbo": "ResembleAI/chatterbox-turbo",
    "resembleai/chatterbox-multilingual": "ResembleAI/chatterbox-multilingual",
    "inworld-ai/realtime-tts-2": "inworld-ai/realtime-tts-2",
}
DEEPINFRA_VOXTRAL_NATIVE = "mistralai/Voxtral-Small-24B-2507"
DEEPINFRA_ADDITIONAL_AUDIO = frozenset({
    DEEPINFRA_VOXTRAL_NATIVE.lower(),
    *DEEPINFRA_TTS_NATIVE, "nvidia/nemotron-3.5-asr-streaming-multilingual-0.6b",
})

# Do not publish these batch-only adapters on older non-GCP gateways.
MINIMAX_SPEECH_28 = frozenset({"minimax/speech-2.8-hd", "minimax/speech-2.8-turbo"})
FISH_SPEECH = {f"fish-audio/{name}": name for name in ("s3-pro", "s2-pro", "s2.1-pro", "drama-3")}
GEMINI_PREVIEW_SPEECH = {
    "google/gemini-2.5-flash-tts": "gemini-2.5-flash-preview-tts",
    "google/gemini-2.5-pro-tts": "gemini-2.5-pro-preview-tts",
    "google/gemini-3.1-flash-tts-preview": "gemini-3.1-flash-tts-preview",
}
GCP_NATIVE_SPEECH = {
    tencent_media.MUREKA: ("tencent", "mureka-music-v9.5"),
    **{mid: ("fish-audio", native) for mid, native in FISH_SPEECH.items()},
    **{mid: ("google-ai-studio", native) for mid, native in GEMINI_PREVIEW_SPEECH.items()},
}
GEMINI_1K_IMAGES = ("google/gemini-3.1-flash-lite-image", "google/gemini-3-pro-image")

QCP_1066_ASR_ROUTES = frozenset({
    ("elevenlabs", "elevenlabs/scribe-v2"), ("elevenlabs", "elevenlabs/scribe-v2-medical"),
    ("together", "nvidia/parakeet-tdt-0.6b-v3"),
})
GCP_METERED_ASR_ROUTES = frozenset({
    ("google-cloud-speech", "google/chirp-3"),
    ("openai", "openai/gpt-transcribe"), ("fish-audio", "fish-audio/transcribe-1-pro"),
    ("fish-audio", "fish-audio/transcribe-2-pro"), ("grok", "x-ai/grok-stt-2.0"),
    ("meta", "meta/muse-voice-transcribe-1.0"), ("google-ai-studio", "google/gemini-3.5-transcribe"),
})
FAL_SQUARE_IMAGES = {
    # Public ID: (exact endpoint, name, measured billable units at 1K, base USD micros).
    "black-forest-labs/flux-1-dev": ("fal-ai/flux/dev", "FLUX.1 Dev", "1", 25_000),
    "black-forest-labs/flux-2-dev": ("fal-ai/flux-2", "FLUX.2 Dev", "1", 12_000),
    "black-forest-labs/flux-1-krea-dev": ("fal-ai/flux/krea", "FLUX.1 Krea Dev", "1", 25_000),
    "krea/krea-3": ("krea/v3/text-to-image", "Krea 3", "1.2", 30_000),
    "qwen/qwen-image": ("fal-ai/qwen-image", "Qwen Image", "1", 20_000),
    "qwen/qwen-image-2512": ("fal-ai/qwen-image-2512", "Qwen Image 2512", "1", 20_000),
    "tongyi-mai/z-image-turbo": ("fal-ai/z-image/turbo", "Z-Image Turbo", "1", 5_000),
    "fal/flux-2-flash": ("fal-ai/flux-2/flash", "FLUX.2 Flash", "1", 5_000),
    "fal/flux-2-turbo": ("fal-ai/flux-2/turbo", "FLUX.2 Turbo", "1", 8_000),
    "krea/krea-2-turbo": ("fal-ai/krea-2/turbo", "Krea 2 Turbo", "1", 8_000),
    "black-forest-labs/flux-2-klein-4b-base": ("fal-ai/flux-2/klein/4b/base", "FLUX.2 Klein 4B Base", "1", 9_000),
    "black-forest-labs/flux-2-klein-9b-base": ("fal-ai/flux-2/klein/9b/base", "FLUX.2 Klein 9B Base", "1", 11_000),
    "fal/flux-1-srpo": ("fal-ai/flux-1/srpo", "FLUX.1 SRPO Dev", "1", 25_000),
    "ideogram/ideogram-v4": ("ideogram/v4", "Ideogram V4", "1.5", 15_000),
    "ideogram/ideogram-v4-fast": ("ideogram/v4/fast", "Ideogram V4 Fast", "1.5", 10_500),
    "ideogram/ideogram-v4-instant": ("ideogram/v4/instant", "Ideogram V4 Instant", "1.5", 7_500),
    "tongyi-mai/z-image-turbo-tiling": ("fal-ai/z-image/turbo/tiling", "Z-Image Turbo Tiling", "1", 20_000),
    "black-forest-labs/flux-1.1-pro": ("fal-ai/flux-pro/v1.1", "FLUX 1.1 Pro", "1", 40_000),
    "black-forest-labs/flux-1-kontext-pro": ("fal-ai/flux-pro/kontext/text-to-image", "FLUX.1 Kontext Pro", "1", 40_000),
    "black-forest-labs/flux-1-kontext-max": ("fal-ai/flux-pro/kontext/max/text-to-image", "FLUX.1 Kontext Max", "1", 80_000),
}
FAL_KONTEXT_IMAGES = frozenset({
    "black-forest-labs/flux-1-kontext-pro",
    "black-forest-labs/flux-1-kontext-max",
})
FAL_JPEG_IMAGES = FAL_KONTEXT_IMAGES | {"black-forest-labs/flux-1.1-pro"}
DEEPINFRA_RERANK_ADDITIONS = {
    "qwen/qwen3-reranker-4b": "Qwen/Qwen3-Reranker-4B",
    "nvidia/nemotron-3.5-rerank-8b-bf16": "nvidia/Nemotron-3.5-Rerank-8B-BF16",
    "nvidia/llama-nemotron-rerank-vl-1b-v2": "nvidia/llama-nemotron-rerank-vl-1b-v2",
}
# QCP #1044 runs these exact new or repaired native routes on GCP only.
QCP_1044_GCP_ROUTES = frozenset({
    *(("fal", mid) for mid in FAL_SQUARE_IMAGES),
    *(("deepinfra", mid) for mid in DEEPINFRA_RERANK_ADDITIONS),
    *(("cohere", "cohere/" + native) for native in COHERE_COMMAND_NATIVE),
    ("deepinfra", "qwen/qwen3-reranker-0.6b"),
    ("elevenlabs", "elevenlabs/eleven-v4"),
    ("elevenlabs", "elevenlabs/eleven-v4-turbo"),
    ("elevenlabs", "elevenlabs/eleven-v3-conversational"),
    ("elevenlabs", "elevenlabs/eleven-flash-v2"),
    ("deepinfra", "qwen/qwen3-reranker-8b"),
    ("deepinfra", "qwen/qwen3-asr-0.6b"),
    ("deepinfra", "qwen/qwen3-asr-1.7b"),
    ("deepinfra", "nvidia/nemotron-3.5-transcribe"),
    ("perceptron-inc", "perceptron/perceptron-mk1.5"),
    ("bfl", "black-forest-labs/flux-3-image-klein"),
    ("bfl", "black-forest-labs/flux-3-image"),
    ("bfl", "black-forest-labs/flux-3-1-image"),
    ("krea", "krea/krea-2-large"),
    ("krea", "krea/krea-2-medium-turbo"),
    ("recraft", "recraft/recraft-v4.1-flash-v2"),
    ("byteplus", "bytedance-seed/seedream-4.5"),
    ("byteplus", "bytedance-seed/seedream-5-0-flash"),
    ("byteplus", "bytedance-seed/seedream-5-0-pro"),
    ("baseten", "decision-models/baseten-bison-latest"),
    ("baseten", "decision-models/baseten-groundhog-latest"),
    ("baseten", "decision-models/baseten-joey-2b-latest"),
})
# NEAR Direct is retired. Only the GCP image includes the verified v4 GLM
# transport and gateway pin (quill-cloud-proxy #1274, #1279).
NEAR_AI_GATEWAY_MODEL = "z-ai/glm-5.3-flash"
NEAR_AI_GATEWAY_REGIONS = frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
MISTRAL_TYPED_MODELS = frozenset({
    "mistralai/codestral-embed", "mistralai/mistral-embed", "mistralai/voxtral-mini-tts-3",
    "mistralai/voxtral-mini-transcribe-3", "mistralai/voxtral-small-transcribe-3",
})
TINFOIL_INKLING_SMALL = "thinkingmachines/inkling-2-small"
TINFOIL_QWEN_EMBED_TEXT = "qwen/qwen3-embedding-0.6b-tinfoil"
PHALA_QWEN_NATIVE = "qwen/qwen3-embedding-8b"
PHALA_QWEN_EMBED = PHALA_QWEN_NATIVE + "-phala"
# Discovery prices the whole GLM family. The enclave's phalaModelMap and
# directModelID reject unreviewed IDs (QUILL-ROUTER-P3). Require an exact
# pair: the native namespace also determines the route's privacy tier.
_PHALA_GLM_DISPATCH = frozenset({
    ("z-ai/glm-4.7", "phala/glm-4.7"),
    ("z-ai/glm-4.7-flash", "phala/glm-4.7-flash"),
    ("z-ai/glm-5", "phala/glm-5"),
    ("z-ai/glm-5.2", "phala/glm-5.2"),
    ("z-ai/glm-5.2", "z-ai/glm-5.2"),
})
# Require the actual gateway origin, not the authorizer's default region.
# Sail's replacement key is provisioned on GCP only. Nitro's sealed bundle
# has the rejected key and Azure's bundle has no Sail entry (QUILL-ROUTER-NM).
EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER = {
    slug: frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
    for slug in ("lyber", "juice", "doubleword", "particle", "primalabs", "liquid", "sail-research",
                 "hetzner", "lithosai", "onton", "stealth", "general-reasoning",
                 "river", "subquadratic", *OPEN_CHAT_EDITIONS)
}
# No discovered sibling inherits the attested gateway contract.
EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER["confidential-ai"] = frozenset()
# The team-scoped Friendli credential is only provisioned on GCP. Customer
# keys do not use the operator's team, so this is not a provider-wide rule.
# Phala's replacement key (December 17) is also GCP-only: the sealed AWS and
# Azure bundles still hold the rejected one. The same goes for Inceptron's
# (December 19), W&B's (December 21), Thinking Machines' (December 24), and
# Chutes' (December 25; the old key's account is out of funds).
# Drop each entry once those bundles are rebuilt and serving.
CREDENTIAL_GATEWAY_REGIONS = {
    (slug, "Credits"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
    for slug in ("friendli", "phala", "inceptron", "wandb", "thinkingmachines", "chutes")
}
# Regolo's decision adapter also requires a cloud-local credential. The Azure
# bundle has no Regolo entry; only the GCP fleet is verified for this route.
# OpenAI sells Ultrafast as a tier of these models. The catalog lists each as a
# model of its own, at the Ultrafast price, and the gateway asks for the tier
# (quill-cloud-proxy internal/llm/openai_ultrafast.go holds the same two).
OPENAI_ULTRAFAST_BASE_MODELS = {
    "openai/gpt-6-astra-ultrafast": "openai/gpt-6-astra",
    "openai/gpt-6.2-astra-ultrafast": "openai/gpt-6.2-astra",
}


def openai_lowered_ultrafast(endpoint_id: str, service_tier: str | None) -> bool:
    """Whether a settlement on this endpoint owes less than its Ultrafast price:
    it names the tier OpenAI served, which it does only for another tier."""
    model_id, _, host = endpoint_id.partition("@")
    return service_tier is not None and model_id in OPENAI_ULTRAFAST_BASE_MODELS and host.startswith("openai/")


OPENAI_IMAGE_26 = ("openai/gpt-image-2.6-flare", "openai/gpt-image-2.6-sunburst")
ATLAS_IMAGES = {
    f"midjourney/{version}": f"midjourney/{version}/text-to-image"
    for version in ("niji-8", "v8.1", "v8.2")
}
# QCP #1255 accepts these providers' final usage chunk; older gateways reject
# every reply. Remove once the AWS and Azure gateways run f096d1c6 or later.
USAGE_TRAILER_ROUTES = frozenset(
    (provider, "deepseek/deepseek-v4.1-flash-1017") for provider in ("cloudflare-workers-ai", "neurometric")
)
EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL = {
    ("trustedrouter", PEANUT_ID): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    ("trustedrouter", WALNUT_ID): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    **{("atlas-cloud", model): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for model in ATLAS_IMAGES},
    ("confidential-ai", CONFIDENTIAL_AI_MODEL): qualified_gateway_origin_names(frozenset({
        "us-central1", "us-east4", "europe-west4", "us-west1",
        "aws-eu-west-1", "aws-eu-west-3", "azure-uaenorth", "azure-australiaeast",
    })),
    **{(provider, mid): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for mid, (provider, _) in GCP_NATIVE_SPEECH.items()},
    **{("google-ai-studio", mid): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for mid in GEMINI_1K_IMAGES},
    **{("fireworks", mid): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for mid in FIREWORKS_NATIVE_PROTOCOLS},
    **{(provider, mid): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for mid, (provider, _) in SYSTEM_ONE_ROUTES.items()},
    ("grok", "x-ai/grok-imagine-image-2.0"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    **{("minimax", model): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for model in MINIMAX_SPEECH_28},
    **{("openai", model): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for model in OPENAI_IMAGE_26},
    ("tencent", "tencent/hy-image-v3.5-preview"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    ("tencent", "tencent/hy-image-v3.5"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    ("tencent", "tencent/seedream-image-v5.0-flash"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    ("tencent", "tencent/seedream-image-v5.5"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    **{("tencent", mid): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for mid in tencent_media.METERED},
    # QCP #1400 validates text-only usage and handles OpenAI base64 requests.
    **{("tencent", f"tencent/{native}"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for native in TENCENT_KINFRA_DIMENSIONS},
    **{("alibaba", model): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for model in ("qwen/qwen-image-3", "qwen/qwen-image-3-pro", "qwen/qwen-image-2.1-pro", "qwen/qwen-image-2.1-turbo")},
    ("google-ai-studio", "google/gemini-nano-banana-3"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    **{("deepinfra", model): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for model in DEEPINFRA_ADDITIONAL_AUDIO},
    **{route: frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for route in QCP_1044_GCP_ROUTES | QCP_1066_ASR_ROUTES | GCP_METERED_ASR_ROUTES if route[0] != "google-cloud-speech"},
    ("google-cloud-speech", "google/chirp-3"): frozenset({"us-central1", "us-east4", "us-west1"}),
    **{("mistral", model): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for model in MISTRAL_TYPED_MODELS},
    # QCP #1025 admits this managed identity. A control-plane rollout
    # alone does not upgrade the AWS or Azure gateway.
    ("tinfoil", TINFOIL_INKLING_SMALL): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    ("tinfoil", DEEPSEEK_FLASH_1214): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    # QCP #1092 admits Tinfoil's Qwen3 embedding identity; only the GCP fleet
    # runs it until the AWS/Azure gateways are rolled.
    ("tinfoil", TINFOIL_QWEN_EMBED_TEXT): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    ("phala", PHALA_QWEN_EMBED): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    # Publish only after the normal QCP #968 rollout completes on these fleets.
    ("scaledown", "scaledown/toolcall"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    **{("cloudflare-workers-ai", mid): CLAIRIC_GATEWAY_REGIONS for mid in CLOUDFLARE_CLAIRIC_MODELS},
    ("regolo", "cloudflare/clef-flash"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    ("google-ai-studio", "google/gemini-decision-1"): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}),
    **{("baseten", model_id): BASETEN_SYSTEMONE_GATEWAY_REGIONS for model_id in BASETEN_SYSTEMONE_MODEL_IDS},
    ("near-ai", NEAR_AI_GATEWAY_MODEL): NEAR_AI_GATEWAY_REGIONS,
    ("near-ai", NEAR_SAGE2): NEAR_SAGE2_REGIONS,
    # QCP #1305 reports these two without their cached tokens, as the settle rule
    # below expects. An older AWS gateway includes them, which would bill them twice.
    **{("azure", mid): frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"})
       for mid in ("anthropic/claude-opus-5.6", "anthropic/claude-sonnet-5.6")},
    **{route: frozenset({"us-central1", "us-east4", "europe-west4", "us-west1"}) for route in USAGE_TRAILER_ROUTES},
}

# Fugu reports additive provider-side orchestration tokens only after a call.
# They are included in exact settlement, but may exceed the caller-derived
# estimate. Regional quota leases cap settlement to their initial escrow, so
# Fugu must stay on the global typed ledger until leases support exact overruns.

# Sakana's terms exclude the EEA, UK, and Switzerland, and its edge returns an
# HTML 403 to the europe-west4 gateway. The canonical API currently includes
# every gateway region in one DNS answer, so a region-local exclusion would
# make ordinary Namazu calls fail nondeterministically. Keep the discovered
# model visible but globally unroutable until canonical steering can guarantee
# a supported egress region without bypassing Sakana's geographic policy.


def baseten_systemone_model_reviewed(model_id: str, upstream_id: str | None = None) -> bool:
    return model_id in BASETEN_SYSTEMONE_MODEL_IDS and (upstream_id or model_id) == model_id


def provider_model_operator_held(
    provider_slug: str, model_id: str, upstream_id: str | None = None,
) -> bool:
    if provider_slug in PROVIDER_INCIDENT_HOLD_REASONS:
        return True
    native_prefix = _NATIVE_HOSTED_MODEL_PREFIXES.get(provider_slug)
    native_id = upstream_id or model_id
    # Maple now maps the old ID to a different checkpoint. Never substitute it.
    if provider_slug == "maple" and (model_id == MAPLE_MODEL_ID or native_id == MAPLE_NATIVE_ID):
        return True
    if provider_slug == "near-ai":
        if model_id == NEAR_SAGE2 and native_id == NEAR_SAGE2:
            return not NEAR_SAGE2_REGIONS
        if model_id != NEAR_AI_GATEWAY_MODEL or native_id != NEAR_AI_GATEWAY_MODEL:
            return True
    if provider_slug == "general-reasoning":
        return model_id != RELIC_MODEL or native_id != RELIC_NATIVE
    if provider_slug in OPEN_CHAT_EDITIONS:
        relay = ""
        if provider_slug == "openuncensored" and "--" in model_id:
            relay = model_id.removeprefix("openuncensored/").split("--", 1)[0]
        expected = open_edition_model(provider_slug, native_id, relay=relay)
        return not expected or model_id != expected
    if provider_slug == "river":
        return RIVER_MODELS.get(native_id) != model_id
    if provider_slug == "subquadratic":
        return SUBQ_MODELS.get(native_id) != model_id
    if provider_slug == "stealth":
        return model_id != STEALTH_ELIZA_QUARK or native_id != STEALTH_ELIZA_QUARK
    if provider_slug == "onton":
        # The base ID returned Neural, including mixed IDs in one stream.
        return model_id != ONTON_NEURAL or native_id != ONTON_NEURAL
    if provider_slug == "phala" and (
        model_id.startswith("z-ai/glm-") or native_id.startswith(("phala/glm-", "z-ai/glm-"))
    ) and (model_id, native_id) not in _PHALA_GLM_DISPATCH:
        return True
    # November 6: the provider removed these IDs and returns 401
    # model_not_authorized. Do not silently substitute the new dated model.
    if provider_slug == "confidential-ai" and (
        model_id.casefold() in CONFIDENTIAL_AI_RETIRED_MODEL_IDS
        or native_id.casefold().replace("deepseek-ai/", "deepseek/", 1)
        in CONFIDENTIAL_AI_RETIRED_MODEL_IDS
    ):
        return True
    # Makora's generic model feed advertises text output for these, but its
    # chat API rejects them. Stale manifests must not restore either key path.
    if provider_slug == "makora" and (
        model_id.casefold() in MAKORA_NON_CHAT_MODEL_IDS
        or native_id.casefold() in MAKORA_NON_CHAT_MODEL_IDS
    ):
        return True
    # System One decisions share /models with chat but use a different API.
    # Only reviewed IDs, under their exact native ID, may route, and catalog
    # ingest admits them only as decide routes. Everything else stays held.
    if provider_slug == "baseten" and (
        native_id.startswith(BASETEN_SYSTEMONE_PREFIX)
        or model_id.startswith(BASETEN_SYSTEMONE_PREFIX)
    ):
        return not baseten_systemone_model_reviewed(model_id, upstream_id)
    if native_prefix is not None and not native_id.startswith(native_prefix):
        if (provider_slug, native_id) not in _NATIVE_HOSTED_MODEL_EXCEPTIONS:
            return True
    return (provider_slug, model_id) in OPERATOR_HELD_PROVIDER_MODELS


def provider_route_reviewed_hold(
    provider_slug: str, model_id: str, upstream_id: str | None = None,
) -> bool:
    """A reviewed operator decision keeps this route dark: an operator hold,
    a provider incident, or a prepaid billing hold. Such a route is held on
    purpose, not drifted, so freshness reports read it from here."""
    return (
        provider_slug in PREPAID_PROVIDER_HOLD_REASONS
        or provider_model_operator_held(provider_slug, model_id, upstream_id)
    )


def provider_model_requires_exact_global_settlement(
    provider_slug: str,
    model_id: str,
) -> bool:
    return (provider_slug, model_id) in EXACT_GLOBAL_SETTLEMENT_PROVIDER_MODELS


def provider_model_uses_passthrough_retail_price(
    provider_slug: str,
    model_id: str,
) -> bool:
    return (provider_slug, model_id) in PASSTHROUGH_RETAIL_PROVIDER_MODELS


# Prompt accounting on the settle wire. A request's input count EXCLUDES its
# cached tokens (cache reads and writes are counted beside it) when the enclave
# relays Anthropic-native usage: the anthropic slug itself, and the two
# resellers that dispatch an anthropic/ model to Anthropic's own runtime
# (enclave-go/internal/llm/multi.go: amazon-bedrock for an upstream id under
# us.anthropic., google-vertex for a direct model id under claude-), plus
# the two Azure Foundry deployments on the native Messages wire. Every
# other provider's input count includes its cached subset. The synchronous
# settle (settle_outbox_apply.normalized_prompt_accounting), the outbox repair
# path, the async settle boundary and the frozen async billing snapshot
# (billing_snapshot's prompt convention) all read this one rule, keyed on the
# provider slug and the router model id, the two fields every one of them has.
# A heartbeat is NOT on the settle wire: its input count is the whole prompt for
# every provider, and Stage D's delivered-usage billing never asks this rule
# (storage_gcp_stage_d.normalized_delivered_prompt: the heartbeat's running
# charge and cap check, the reaper's snapshot booking and its generation).
# tests/test_resold_claude_cache_accounting.py holds it to the enclave's
# dispatch conditions over the whole catalog.
CACHE_EXCLUSIVE_INPUT_PROVIDERS = frozenset({"anthropic"})
CACHE_EXCLUSIVE_INPUT_RESELLERS = frozenset({"amazon-bedrock", "google-vertex"})
CACHE_EXCLUSIVE_INPUT_PUBLISHER_PREFIX = "anthropic/"
AZURE_NATIVE_CLAUDE_MODELS = ("anthropic/claude-opus-5.6", "anthropic/claude-sonnet-5.6")


def provider_input_excludes_cache(provider_slug: str, model_id: str | None = None) -> bool:
    """Whether the reported input count of a request served by this provider,
    for this router model id, excludes its cached tokens.

    Without a model id (a caller that knows the slug alone) the answer is the
    slug's: true for anthropic, false for every other provider.
    """
    # Equality, not set membership: any value (a slug of another type included)
    # answers as `provider_slug == "anthropic"` did, without raising.
    if any(provider_slug == name for name in CACHE_EXCLUSIVE_INPUT_PROVIDERS):
        return True
    if provider_slug == "azure" and model_id in AZURE_NATIVE_CLAUDE_MODELS:
        return True
    return (
        model_id is not None
        and any(provider_slug == name for name in CACHE_EXCLUSIVE_INPUT_RESELLERS)
        and model_id.startswith(CACHE_EXCLUSIVE_INPUT_PUBLISHER_PREFIX)
    )


# Endpoints whose provider reports its own context size to choose a price tier
# (the settle body's price_tier_input_tokens). Only Fugu defines one.
PRIVATE_PRICE_TIER_BASIS_PROVIDER_MODELS = frozenset({("sakana", SAKANA_FUGU_MODEL_ID)})


def provider_model_has_private_price_tier_basis(provider_slug: str, model_id: str) -> bool:
    """Whether the provider reports its own context size to choose a price tier.

    The synchronous settle reads the reported basis for these pinned models
    alone. A frozen async billing snapshot selects tiers by the total prompt
    and cannot represent it, so authorize answers such a request
    async_eligible false.
    """
    return any(
        provider_slug == provider and model_id == model
        for provider, model in PRIVATE_PRICE_TIER_BASIS_PROVIDER_MODELS
    )


def credential_available_from_gateway_region(provider: str, usage_type: str, origin: str | None) -> bool:
    regions = CREDENTIAL_GATEWAY_REGIONS.get((provider, usage_type))
    return regions is None or origin in regions


def bedrock_gateway_regions(model_id: str) -> frozenset[str]:
    if model_id == "anthropic/claude-opus-5.6":
        # Pending account-specific ZDR approval. Never substitute Mantle.
        return frozenset()
    if model_id not in BEDROCK_RUNTIME_PROFILES:
        return BEDROCK_GATEWAY_REGIONS
    regions = BEDROCK_RUNTIME_GATEWAY_REGIONS
    if model_id == "anthropic/claude-sonnet-5.6":
        regions = regions & BEDROCK_SONNET_56_GATEWAY_REGIONS
    return qualified_gateway_origin_names(regions)


def decision_models_id(provider_slug: str, native_id: object) -> str | None:
    """Our id for a model in Decision Models' catalog, or None if we cannot name it.

    Models of other authors go by their Hugging Face name there. Every page
    address and API path here has one slash in a model id, after the provider, so
    "Author/Model-7B" is listed as "<provider>/author-model-7b". The request still
    names the model exactly as the provider does.
    """
    if (
        provider_slug not in DECISION_MODELS_PROVIDERS
        or not isinstance(native_id, str)
        or len(native_id) > 128
        or native_id.count("/") > 1
    ):
        return None
    name = re.sub(r"[/_]", "-", native_id.lower()) if native_id.isascii() else ""
    return f"{provider_slug}/{name}" if re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", name) else None


def decision_models_sells_text_alone(native_id: str) -> bool:
    """Whether we may sell this model of Decision Models, without its images.

    A request with an image costs several times more there, and we do not bill
    for that. The gateway refuses an image for every model but s1-vision, and a
    vision model without images is not worth its price.
    """
    return "vision" not in native_id.lower()


def explicit_gateway_regions(provider_slug: str, model_id: str) -> frozenset[str] | None:
    """The gateway regions this route is limited to, or None if it has no such limit."""
    regions = EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL.get(
        (provider_slug, model_id), EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER.get(provider_slug),
    )
    if (
        regions is None and provider_slug in DECISION_MODELS_PROVIDERS
        and not model_id.startswith(f"{provider_slug}/s1-")
    ):
        return DECISION_MODELS_GATEWAY_REGIONS
    return regions


def provider_model_available_from_gateway_region(
    provider_slug: str,
    model_id: str,
    gateway_region: str,
) -> bool:
    if provider_slug == "maple":
        return gateway_region in qualified_gateway_origin_names(maple_gateway_regions(model_id))
    if provider_slug == "amazon-bedrock":
        return gateway_region in bedrock_gateway_regions(model_id)
    required_regions = explicit_gateway_regions(provider_slug, model_id)
    if required_regions is not None:
        return gateway_region in required_regions
    unsupported = UNSUPPORTED_GATEWAY_REGIONS_BY_PROVIDER_MODEL.get(
        (provider_slug, model_id),
        frozenset(),
    )
    return gateway_region not in unsupported
