"""Phala model discovery with route-specific confidentiality boundaries.

Phala runs inference inside Intel TDX + NVIDIA Confidential Compute
TEEs. Most TrustedRouter routes use their GPU-TEE tier (the
`phala/<bare>` model id form). Phala also exposes upstream-author
pass-through IDs for supported open-weight families. Those exact routes
are classified as Standard from their upstream ID and must never inherit
the confidential posture of `phala/*`. See
docs.phala.com/phala-cloud/confidential-ai/confidential-model/confidential-ai-api
for the official model-id convention.

This adapter is API-direct (no HTML scraping, no LLM self-heal):
GET https://inference.phala.com/v1/models returns Phala's served models
WITH its own `pricing` block (USD/token). For phala-prefixed ids
the block carries the rate the confidential tier charges; we
strip the `phala/` prefix, look up the OR-canonical form in
`_NATIVE_TO_OR_ID`, and emit a ModelPrice for it.

This first-party catalog is public. Do not send inference credentials or
fall back to Redpill's separate catalog. A failed fetch must retain the
last-known-good catalog, not silently change providers. Discovery alone
does not change the runtime transport or attest a route's confidentiality.

Ordinary future GLM releases are normalized automatically. Other families
remain on reviewed explicit mappings. Arbitrary proprietary rows and rows
without embedded prices remain blocked.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_TRANSPORT_RETRIES,
    PROVIDER_FETCH_UA,
    ModelPrice,
    ProviderPricingResult,
    validate,
)
from scripts.pricing.catalog_pages import catalog_get
from scripts.pricing.manifest import write_discovered_chat_manifest
from scripts.pricing.model_ids import (
    canonicalize_native_model_id,
    canonicalize_unqualified_model_id,
)
from scripts.pricing.openai_catalog import (
    discover_openai_chat_catalog,
    openai_model_price,
)
from trusted_router.provider_contracts import (
    PHALA_DIRECT_ROUTES,
    PHALA_QWEN_EMBED,
    PHALA_QWEN_NATIVE,
)
from trusted_router.provider_lifecycle import (
    provider_model_retired,
    provider_price_microdollars,
)

SLUG = "phala"
URL = "https://inference.phala.com/v1/models"
EMBEDDING_URL = "https://inference.phala.com/v1/embeddings/models"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "trusted_router"
    / "data"
    / "provider_models"
    / "phala.json"
)

EXPECTED_MODELS = [
    "openai/gpt-oss-120b",
    "deepseek/deepseek-v3.2",
    "z-ai/glm-5",
    "z-ai/glm-5.2",
    "z-ai/glm-5.3-flash",
    "moonshotai/kimi-k2.6",
    "moonshotai/kimi-k3",
    "google/gemma-3-27b-it",
]


# Phala-native id (`phala/<bare>`) → OR-canonical. Source of truth
# is the live /v1/models response on inference.phala.com cross-checked
# against the OR snapshot. Add entries when Phala publishes new
# `phala/<bare>` aliases for OR-known models.
_NATIVE_TO_OR_ID = {
    # The enclave admits this derivative only under its own exact ID.
    "phala/qwen4-35b-a3b-uncensored": "phala/qwen4-35b-a3b-uncensored",
    "phala/gpt-oss-120b": "openai/gpt-oss-120b",
    "phala/gpt-oss-20b": "openai/gpt-oss-20b",
    "phala/deepseek-v3.2": "deepseek/deepseek-v3.2",
    "phala/deepseek-chat-v3.1": "deepseek/deepseek-chat-v3.1",
    "phala/gemma-3-27b-it": "google/gemma-3-27b-it",
    "phala/glm-5": "z-ai/glm-5",
    "phala/glm-5.1": "z-ai/glm-5.1",
    "phala/glm-4.7": "z-ai/glm-4.7",
    "phala/glm-4.7-flash": "z-ai/glm-4.7-flash",
    "phala/kimi-k2.5": "moonshotai/kimi-k2.5",
    "phala/kimi-k2.6": "moonshotai/kimi-k2.6",
    "phala/qwen-2.5-7b-instruct": "qwen/qwen-2.5-7b-instruct",
    "phala/qwen2.5-vl-72b-instruct": "qwen/qwen2.5-vl-72b-instruct",
    "phala/qwen3-vl-30b-a3b-instruct": "qwen/qwen3-vl-30b-a3b-instruct",
    "phala/qwen3.5-27b": "qwen/qwen3.5-27b",
    "phala/qwen3.5-397b-a17b": "qwen/qwen3.5-397b-a17b",
    "phala/qwen3-coder-next": "qwen/qwen3-coder-next",
    "phala/qwen3-30b-a3b-instruct-2507": "qwen/qwen3-30b-a3b-instruct-2507",
    "phala/mimo-v2-flash": "xiaomi/mimo-v2-flash",
    "phala/minimax-m2.5": "minimax/minimax-m2.5",
}
_STANDARD_PASSTHROUGH_TO_OR_ID = {
    # Explicit mappings remain for reviewed routes and historical context.
    # Runtime privacy classification is based on the exact upstream ID, so all
    # future non-phala pass-through routes are Standard by default.
    "z-ai/glm-5.2": "z-ai/glm-5.2",
    "moonshotai/kimi-k3": "moonshotai/kimi-k3",
    "z-ai/glm-5.3-flash": "z-ai/glm-5.3-flash",
}
_DISCOVERED_ID_MAP = {
    # Models on Phala's own machines, which the gateway pins to Phala.
    **{native: model for model, native in PHALA_DIRECT_ROUTES.items()},
    **_NATIVE_TO_OR_ID,
    **_STANDARD_PASSTHROUGH_TO_OR_ID,
}
UPSTREAM_ID_MAP = {or_id: native_id for native_id, or_id in _DISCOVERED_ID_MAP.items()}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}

# Phala's live catalog can contain unrelated pass-through routes. Only its GLM
# family participates in the strict current-model coverage gate, and the exact
# upstream namespace is unambiguous. Keep every other family on the reviewed
# explicit map above. This family rule admits future priced GLM releases without
# weakening the intentional review gate for Qwen, OpenAI, and other rows.
_AUTO_DISCOVERY_PREFIXES = ("z-ai/glm-",)


def _canonical_discovered_model_id(native_id: str) -> str | None:
    explicit = _DISCOVERED_ID_MAP.get(native_id)
    if explicit is not None:
        return explicit
    if native_id.strip().casefold().startswith("phala/"):
        canonical = canonicalize_unqualified_model_id(native_id)
    else:
        canonical = canonicalize_native_model_id(native_id)
    if canonical is None or not canonical.startswith(_AUTO_DISCOVERY_PREFIXES):
        return None
    return canonical


def _discoverable_rows(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Select one safely normalized, priced upstream route per model.

    If both route forms exist, prefer ``phala/*`` because it selects Phala's
    Confidential AI tier. Invalid or absent pricing never creates a route.
    """

    selected: dict[str, dict[str, Any]] = {}
    for row in rows:
        native_id = row.get("id")
        if not isinstance(native_id, str) or openai_model_price(row) is None:
            continue
        model_id = _canonical_discovered_model_id(native_id)
        if model_id is None:
            continue
        is_confidential = native_id.strip().casefold().startswith("phala/")
        if model_id in selected and not is_confidential:
            continue
        selected[model_id] = row

    ordered = [selected[model_id] for model_id in sorted(selected)]
    explicit_map = {str(row["id"]): model_id for model_id, row in selected.items()}
    return ordered, explicit_map


def _apply_lifecycle_policy(
    prices: dict[str, ModelPrice],
    *,
    at: datetime | str | None = None,
) -> dict[str, ModelPrice]:
    effective = {
        model_id: price
        for model_id, price in prices.items()
        if not provider_model_retired(
            SLUG,
            model_id,
            UPSTREAM_ID_MAP.get(model_id),
            at=at,
        )
    }
    for model_id, existing in tuple(effective.items()):
        announced = provider_price_microdollars(SLUG, model_id, at=at)
        if announced is None:
            continue
        effective[model_id] = ModelPrice(
            announced.prompt_microdollars_per_million_tokens,
            announced.completion_microdollars_per_million_tokens,
            prompt_cached_micro_per_m=existing.tiers[0].prompt_cached_micro_per_m,
        )
    return effective


def _embedding_price(payload: Any) -> ModelPrice | None:
    """Discover only the gateway's approved ACI embedding route, never chat aliases."""
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) and r.get("id") for r in rows):
        raise RuntimeError("phala: invalid embeddings catalog")
    matches = [r for r in rows if r.get("id") == PHALA_QWEN_NATIVE]
    if not matches:
        return None
    row = matches[0]
    if (len(matches) != 1 or row.get("providers") != ["phala"] or row.get("is_tee") is not True
            or row.get("supported_endpoints") != ["/v1/embeddings"]
            or not isinstance(row.get("input_modalities"), list) or "text" not in row["input_modalities"]
            or row.get("output_modalities") != ["embeddings"] or row.get("context_length") != 32768):
        raise RuntimeError("phala: changed Qwen embedding contract")
    price = openai_model_price(row)
    if (price is None or price.prompt_micro_per_m <= 0 or price.completion_micro_per_m != 0
            or price.tiers[0].prompt_cached_micro_per_m is not None):
        raise RuntimeError("phala: invalid input-only embedding price")
    return price


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    _DISCOVERED_MANIFEST_ROWS = {}
    headers = {"User-Agent": PROVIDER_FETCH_UA, "Accept": "application/json"}
    transport = httpx.HTTPTransport(retries=PROVIDER_FETCH_TRANSPORT_RETRIES)
    with httpx.Client(
        timeout=PROVIDER_FETCH_TIMEOUT,
        follow_redirects=False,
        transport=transport,
    ) as client:
        response = catalog_get(client, URL, headers=headers)
        response.raise_for_status()
        payload = response.json()
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not rows:
            raise RuntimeError("phala: /v1/models response has no nonempty data list")
        response = catalog_get(client, EMBEDDING_URL, headers=headers)
        response.raise_for_status()
        embedding = _embedding_price(response.json())
    discoverable_rows, discovered_id_map = _discoverable_rows(
        [row for row in rows if isinstance(row, dict)]
    )
    current_upstream_ids: dict[str, str] = {}
    prices, discovered = discover_openai_chat_catalog(
        discoverable_rows,
        explicit_map=discovered_id_map,
        upstream_id_map=current_upstream_ids,
    )
    # The snapshot merger reads this map after fetch. Assignment, rather than
    # setdefault, is important when Phala moves a model between pass-through
    # and phala/* route forms.
    prices = _apply_lifecycle_policy(prices)
    if not prices:
        raise RuntimeError("phala: /v1/models response has no eligible priced models")
    UPSTREAM_ID_MAP.update(current_upstream_ids)
    _DISCOVERED_MANIFEST_ROWS = {}
    for model_id, row in discovered.items():
        if model_id not in prices:
            continue
        upstream_id = str(row.get("upstream_id") or "")
        row["provider_route_class"] = (
            "confidential_ai"
            if upstream_id.casefold().startswith("phala/")
            else "standard_pass_through"
        )
        _DISCOVERED_MANIFEST_ROWS[model_id] = row
    if embedding is not None:
        UPSTREAM_ID_MAP[PHALA_QWEN_EMBED] = PHALA_QWEN_NATIVE
        prices[PHALA_QWEN_EMBED] = embedding
        _DISCOVERED_MANIFEST_ROWS[PHALA_QWEN_EMBED] = {
            "id": PHALA_QWEN_EMBED, "upstream_id": PHALA_QWEN_NATIVE,
            "display_name": "Qwen3 Embedding 8B (Phala)", "title": PHALA_QWEN_NATIVE,
            "provider_route_class": "aci_embedding", "source": EMBEDDING_URL,
            "model_type": "embedding", "context_length": 32768, "status": 1,
            "input_modalities": ["text"], "output_modalities": ["embeddings"],
            "features": [], "endpoints": ["embeddings"],
        }
    notes: list[str] = []
    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        notes.append(f"validation notes: {errors}")

    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=URL,
        notes=notes,
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=URL,
    )
