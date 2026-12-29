"""Temporary model admission holds for staggered gateway releases."""

from __future__ import annotations

import os
from dataclasses import replace

from trusted_router import tencent_media
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.gateway_confidential_routes import (
    confidential_ai_managed_endpoint,
    local_gateway_endpoint,
    phala_managed_embedding,
)
from trusted_router.image_generation import (
    ALIBABA_IMAGES,
    GOOGLE_SQUARE_IMAGES,
    TENCENT_IMAGES,
    XAI_IMAGINE_2,
)
from trusted_router.provider_contracts import (
    ATLAS_IMAGES,
    BEDROCK_RUNTIME_PROFILES,
    COHERE_COMMAND_NATIVE,
    CREDENTIAL_GATEWAY_REGIONS,
    DECISION_MODELS_PROVIDERS,
    DEEPINFRA_ADDITIONAL_AUDIO,
    DEEPINFRA_RERANK_ADDITIONS,
    DEEPINFRA_TTS_NATIVE,
    DEEPINFRA_VOXTRAL_NATIVE,
    DEEPSEEK_FLASH_1214,
    FAL_SQUARE_IMAGES,
    GCP_METERED_ASR_ROUTES,
    GCP_NATIVE_SPEECH,
    LOCAL_GATEWAY_MODELS,
    MINIMAX_SPEECH_28,
    MISTRAL_TYPED_MODELS,
    OPENAI_IMAGE_26,
    OPENAI_ULTRAFAST_BASE_MODELS,
    PHALA_QWEN_EMBED,
    QCP_1044_GCP_ROUTES,
    QCP_1066_ASR_ROUTES,
    SYSTEM_ONE_ROUTES,
    TINFOIL_FLASH_1214_NATIVE,
    TINFOIL_INKLING_SMALL,
    USAGE_TRAILER_ROUTES,
    credential_available_from_gateway_region,
    maple_managed_endpoint,
    provider_model_available_from_gateway_region,
)
from trusted_router.regions import cloud_for_region


def _gateway_cloud_upgraded() -> bool:
    # Match Settings.effective_serving_region without loading credentials.
    region = os.environ.get("TR_SERVING_REGION") or os.environ.get("TR_PRIMARY_REGION")
    if region and cloud_for_region(region) == "gcp":
        return True
    if not region and os.environ.get("TR_ENVIRONMENT", "local").lower() in {"local", "test"}:
        return True
    return False


def unavailable_gateway_model_ids() -> frozenset[str]:
    # QCP bfac8577 adds the native Azure decision protocol. Only the GCP
    # gateway fleet has that release; secondary control planes update alone.
    return frozenset() if _gateway_cloud_upgraded() else frozenset({"microsoft/microsoft-decision-1"})


def unavailable_gateway_routes() -> frozenset[tuple[str, str]]:
    # QCP dc6eae3d adds these media protocols and the approved Privatemode
    # v1.59 trust pin. GCP's eight instances are verified; AWS/Azure are not.
    # Their automatic control-plane catch-up does not update their gateways.
    if _gateway_cloud_upgraded():
        return frozenset()
    return frozenset({
        ("deepseek/deepseek-ocr-2", "privatemode"),
        ("nomic-ai/nomic-embed-text", "tinfoil"),
        ("qwen/qwen3-embedding-4b", "privatemode"),
        ("openai/whisper-large-v3", "privatemode"),
        ("mistralai/voxtral-mini-3b-2507", "privatemode"),
        ("mistralai/voxtral-small-24b", "tinfoil"),
        # Admitted by a later QCP release that only the GCP fleet runs.
        ("qwen/qwen3-embedding-0.6b-tinfoil", "tinfoil"),
    })


_QUALIFIED_NATIVE_ORIGINS = {
    **{("fal", mid): spec[0] for mid, spec in FAL_SQUARE_IMAGES.items()},
    **{("deepinfra", mid): native for mid, native in DEEPINFRA_RERANK_ADDITIONS.items()},
    **{("deepinfra", mid): native for mid, native in DEEPINFRA_TTS_NATIVE.items()},
    ("deepinfra", DEEPINFRA_VOXTRAL_NATIVE.lower()): DEEPINFRA_VOXTRAL_NATIVE,
    ("krea", "krea/krea-2-large"): "krea/krea-2/large",
    ("krea", "krea/krea-2-medium-turbo"): "krea/krea-2/medium-turbo",
    ("recraft", "recraft/recraft-v4.1-flash-v2"): "recraftv4_1_flash_v2",
    ("byteplus", "bytedance-seed/seedream-4.5"): "seedream-4-5-251128",
    ("byteplus", "bytedance-seed/seedream-5-0-flash"): "dola-seedream-5-0-flash-260915",
    ("byteplus", "bytedance-seed/seedream-5-0-pro"): "dola-seedream-5-0-pro-260628",
}


def _gateway_regions_for_control_plane(control_plane_region: str) -> tuple[str, ...]:
    # Deployment scripts use native cloud region IDs. Catalog publication is
    # not authorization: request origins still require the exact gateway ID.
    region = {
        "eu-west-1": "aws-eu-west-1",
        "eu-west-3": "aws-eu-west-3",
        "uaenorth": "azure-uaenorth",
    }.get(control_plane_region, control_plane_region)
    # Sao Paulo runs a control plane, not a gateway. Its GCP catalog must stay
    # consistent with the qualified GCP fleet without admitting a new origin.
    return (
        ("us-central1", "us-east4", "europe-west4", "us-west1")
        if region == "southamerica-east1" else (region,)
    )


def _runtime_catalog_available(endpoint: ModelEndpoint, control_plane_region: str) -> bool:
    if endpoint.model_id in ATLAS_IMAGES and (
        endpoint.provider != "atlas-cloud" or endpoint.usage_type != "Credits"
        or endpoint.upstream_id != ATLAS_IMAGES[endpoint.model_id]
    ):
        return False
    if endpoint.model_id in SYSTEM_ONE_ROUTES and (
        endpoint.usage_type != "Credits"
        or (endpoint.provider, endpoint.upstream_id) != SYSTEM_ONE_ROUTES[endpoint.model_id]
    ):
        return False
    if endpoint.model_id in GCP_NATIVE_SPEECH and (
        endpoint.usage_type != "Credits"
        or (endpoint.provider, endpoint.upstream_id) != GCP_NATIVE_SPEECH[endpoint.model_id]
    ):
        return False
    if endpoint.model_id in GOOGLE_SQUARE_IMAGES and (
        endpoint.provider != "google-ai-studio" or endpoint.usage_type != "Credits"
        or endpoint.upstream_id != endpoint.model_id.removeprefix("google/")
    ):
        return False
    if endpoint.model_id in tencent_media.METERED and (
        endpoint.provider != "tencent" or endpoint.usage_type != "Credits"
        or endpoint.upstream_id != endpoint.model_id.removeprefix("tencent/")
    ):
        return False
    if endpoint.model_id in TENCENT_IMAGES and (
        endpoint.provider != "tencent" or endpoint.usage_type != "Credits" or endpoint.upstream_id != TENCENT_IMAGES[endpoint.model_id]
    ):
        return False
    if endpoint.provider == "grok" and endpoint.model_id == XAI_IMAGINE_2:
        if endpoint.usage_type != "Credits" or endpoint.upstream_id != "grok-imagine-image-2.0":
            return False
    if endpoint.model_id in MINIMAX_SPEECH_28 and (
        endpoint.provider != "minimax" or endpoint.usage_type != "Credits"
        or endpoint.upstream_id != endpoint.model_id.removeprefix("minimax/")
    ):
        return False
    if endpoint.model_id in OPENAI_IMAGE_26 and (
        endpoint.provider != "openai" or endpoint.usage_type != "Credits"
        or endpoint.upstream_id != endpoint.model_id.removeprefix("openai/")
    ):
        return False
    if endpoint.provider == "alibaba" and endpoint.model_id in ALIBABA_IMAGES:
        if endpoint.usage_type != "Credits" or endpoint.upstream_id != ALIBABA_IMAGES[endpoint.model_id][0]:
            return False
    if endpoint.model_id in LOCAL_GATEWAY_MODELS and not local_gateway_endpoint(endpoint):
        return False
    native = _QUALIFIED_NATIVE_ORIGINS.get((endpoint.provider, endpoint.model_id))
    if native is not None and (endpoint.usage_type != "Credits" or endpoint.upstream_id != native):
        return False
    if endpoint.provider == "cohere" and endpoint.model_id.removeprefix("cohere/") in COHERE_COMMAND_NATIVE:
        if endpoint.usage_type != "Credits" or endpoint.model_id.removeprefix("cohere/") != endpoint.upstream_id:
            return False
    if (endpoint.provider == "tinfoil" and endpoint.model_id == TINFOIL_INKLING_SMALL
            and (endpoint.usage_type != "Credits" or endpoint.upstream_id != "inkling-2-small")):
        return False
    if ((endpoint.provider, endpoint.model_id) == ("tinfoil", DEEPSEEK_FLASH_1214)
            and endpoint.upstream_id != TINFOIL_FLASH_1214_NATIVE):
        return False
    if endpoint.provider == "confidential-ai" and not confidential_ai_managed_endpoint(endpoint):
        return False
    if (endpoint.provider, endpoint.model_id) == ("phala", PHALA_QWEN_EMBED) and not phala_managed_embedding(endpoint):
        return False
    if endpoint.provider == "maple" and not maple_managed_endpoint(
        endpoint.model_id, endpoint.upstream_id, endpoint.usage_type,
    ):
        return False
    return any(
        credential_available_from_gateway_region(endpoint.provider, endpoint.usage_type, gateway_region)
        and provider_model_available_from_gateway_region(endpoint.provider, endpoint.model_id, gateway_region)
        for gateway_region in _gateway_regions_for_control_plane(control_plane_region)
    )


def apply_gateway_admission_holds(
    models: dict[str, Model],
    endpoints: dict[str, ModelEndpoint],
    *,
    held: dict[str, tuple[Model, ModelEndpoint]] | None = None,
) -> None:
    unavailable_models = unavailable_gateway_model_ids()
    unavailable_routes = unavailable_gateway_routes()
    # Bedrock requires QCP #535 (including its AWS vsock tunnel and Azure
    # sealed-bundle entry). Automatic CP catch-up cannot upgrade those gateways.
    legacy_bedrock_unavailable = not _gateway_cloud_upgraded()
    region = os.environ.get("TR_SERVING_REGION") or os.environ.get("TR_PRIMARY_REGION", "")
    if not region and os.environ.get("TR_ENVIRONMENT", "local").lower() in {"local", "test"}:
        # Match the local Settings default for previews/social-card generation.
        # Production with missing or unknown region evidence still fails closed.
        region = "us-central1"
    gateway_regions = _gateway_regions_for_control_plane(region)
    affected_models = {model_id for model_id, _ in unavailable_routes}
    for identity, endpoint in tuple(endpoints.items()):
        bedrock_runtime = endpoint.provider == "amazon-bedrock" and endpoint.model_id in BEDROCK_RUNTIME_PROFILES
        google_decision = (endpoint.provider, endpoint.model_id) == ("google-ai-studio", "google/gemini-decision-1")
        mistral_typed = endpoint.provider == "mistral" and endpoint.model_id in MISTRAL_TYPED_MODELS
        tinfoil_scoped = endpoint.provider == "tinfoil" and endpoint.model_id in {
            TINFOIL_INKLING_SMALL, DEEPSEEK_FLASH_1214,
        }
        route = (endpoint.provider, endpoint.model_id)
        gcp_native = route in QCP_1044_GCP_ROUTES or route in QCP_1066_ASR_ROUTES or route in GCP_METERED_ASR_ROUTES
        alibaba_image = endpoint.provider == "alibaba" and endpoint.model_id in ALIBABA_IMAGES
        deepinfra_audio = endpoint.provider == "deepinfra" and endpoint.model_id in DEEPINFRA_ADDITIONAL_AUDIO
        xai_image = route == ("grok", XAI_IMAGINE_2)
        runtime_unavailable = (
            (endpoint.provider in {
                "maple", "confidential-ai", "friendli", "phala", "inceptron", "wandb", "thinkingmachines",
                "chutes",
            } or bedrock_runtime or google_decision
             or tinfoil_scoped or xai_image or endpoint.provider in DECISION_MODELS_PROVIDERS
             or mistral_typed or gcp_native or alibaba_image or deepinfra_audio or route in USAGE_TRAILER_ROUTES
             or endpoint.model_id in LOCAL_GATEWAY_MODELS or endpoint.model_id in SYSTEM_ONE_ROUTES
             or endpoint.model_id in TENCENT_IMAGES or endpoint.model_id in tencent_media.METERED
             or endpoint.model_id in GOOGLE_SQUARE_IMAGES
             or endpoint.model_id in ATLAS_IMAGES
             or endpoint.model_id in GCP_NATIVE_SPEECH
             or endpoint.model_id in MINIMAX_SPEECH_28 or endpoint.model_id in OPENAI_IMAGE_26
             or endpoint.model_id in OPENAI_ULTRAFAST_BASE_MODELS)
            and not _runtime_catalog_available(endpoint, region)
        )
        mantle_unavailable = endpoint.provider == "amazon-bedrock" and not bedrock_runtime and legacy_bedrock_unavailable
        if runtime_unavailable or mantle_unavailable or endpoint.model_id in unavailable_models or (
            endpoint.model_id, endpoint.provider
        ) in unavailable_routes:
            # Keep credential-gated chat routes settlement-only so calls
            # authorized before the hold can still refund or settle.
            if (
                held is not None
                and runtime_unavailable
                and (endpoint.provider, endpoint.usage_type) in CREDENTIAL_GATEWAY_REGIONS
                and not any(
                    credential_available_from_gateway_region(
                        endpoint.provider, endpoint.usage_type, gateway_region,
                    )
                    for gateway_region in gateway_regions
                )
                and (model := models.get(endpoint.model_id)) is not None
                and model.supports_chat
            ):
                held.setdefault(identity, (model, endpoint))
            affected_models.add(endpoint.model_id)
            del endpoints[identity]
    for model_id in unavailable_models:
        models.pop(model_id, None)
    for model_id in affected_models:
        model = models.get(model_id)
        if model is None:
            continue
        remaining = [endpoint for endpoint in endpoints.values() if endpoint.model_id == model_id]
        if not remaining:
            models.pop(model_id)
        else:
            models[model_id] = replace(
                model,
                prepaid_available=any(not endpoint.is_byok for endpoint in remaining),
                byok_available=any(endpoint.is_byok for endpoint in remaining),
            )
