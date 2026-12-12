"""Arcee authenticated catalog joined to first-party token prices."""

from pathlib import Path

from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec
from trusted_router.provider_contracts import ARCEE_FLASH_1017_MODEL_ID

SLUG = "arcee"
BASE_URL = "https://api.arcee.ai/api/v1"
URL = f"{BASE_URL}/models"
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/arcee.json"
MANIFEST_STALE_FALLBACK = True
EXPLICIT_MODEL_MAP = {
    "trinity-mini": "arcee-ai/trinity-mini",
    "trinity-large-preview": "arcee-ai/trinity-large-preview",
    "trinity-large-thinking": "arcee-ai/trinity-large-thinking",
    "deepseek/deepseek-v4-flash-latest": "deepseek/deepseek-v4-flash",
}
CATALOG = DirectOpenAIProvider(
    DirectOpenAIProviderSpec(
        slug=SLUG,
        base_url=BASE_URL,
        api_key_env="ARCEE_API_KEY",
        explicit_model_map=EXPLICIT_MODEL_MAP,
        expected_models=("deepseek/deepseek-v4-pro-0813", "moonshotai/kimi-k3"),
        operator_hold_reasons={
            # Listing and non-streaming discovery cannot clear a stream failure.
            ARCEE_FLASH_1017_MODEL_ID: "provider-route-unavailable",
            # 2026-10-25: delisted and 404 model.not_accessible. Cover both
            # canonical and historical manifest IDs until a reviewed canary.
            "deepseek/deepseek-v4-flash": "provider-access-unavailable",
            "deepseek/deepseek-v4-flash-latest": "provider-access-unavailable",
            "deepseek/deepseek-v4-pro": "provider-access-unavailable",
            "thinkingmachines/inkling-small": "provider-access-unavailable",
        },
    ),
    manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
