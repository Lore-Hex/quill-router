"""Authenticated Lyber chat catalog: versioned micro-USDC per million tokens."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec

URL = "https://api.lyber.ai/v1/models"
SLUG = "lyber"
MANIFEST_STALE_FALLBACK = True
MANIFEST_PATH = Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/lyber.json"
_OFFERING_POLICIES = {
    "hosted": "inference-net-usage-v1",
    "self_hosted": "self-hosted-cache-v1",
}
_RATES = {
    "input_micro_usdc_per_million_tokens": "prompt",
    "output_micro_usdc_per_million_tokens": "completion",
    "cached_input_micro_usdc_per_million_tokens": "input_cache_read",
}


def canonical_model_id(native_id: str) -> str | None:
    # No aliases or foreign namespaces. Kimi requires a verified organization.
    if "kimi" in native_id or not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*-abliterated", native_id):
        return None
    return f"lyber/{native_id}"


def eligible_checkpoint(row: dict[str, Any]) -> bool:
    meta = row.get("lyber")
    if not isinstance(meta, dict):
        return False
    repo = meta.get("hf_repo")
    return (row.get("owned_by") == "lyber" and row.get("object") == "model"
            and meta.get("ready") is True and meta.get("modified_weights") is True
            and isinstance(repo, str) and bool(repo.strip()) and "kimi" not in repo.casefold())


def normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        model = row.get("id")
        if not isinstance(model, str) or canonical_model_id(model) is None:
            continue
        if model in seen or row.get("owned_by") != "lyber":
            raise ValueError("lyber: ambiguous model identity")
        seen.add(model)
        meta = row.get("lyber")
        if not isinstance(meta, dict) or type(meta.get("ready")) is not bool:
            raise ValueError("lyber: missing readiness")
        if not eligible_checkpoint(row):
            continue
        offering = meta.get("offering")
        policy = _OFFERING_POLICIES.get(offering) if isinstance(offering, str) else None
        billing = row.get("billing")
        # One existing checkpoint changed offering without changing its
        # self-hosted billing version. Withhold its price and canary until
        # they agree; no other version or unknown contract is exempt.
        conflicting = (
            model == "ergo-abliterated" and offering == "hosted"
            and isinstance(billing, dict)
            and billing.get("price_version") == "ergo-abliterated-20261202-v1"
            and billing.get("billing_policy") == _OFFERING_POLICIES["self_hosted"]
        )
        # The hosted service renamed its token meter. Keep the new version
        # separate from self-hosted policies and validate the same three axes.
        hosted_v1 = (offering == "hosted" and isinstance(billing, dict)
                     and billing.get("billing_policy") == "lyber-hosted-usage-v1")
        if (not policy or not isinstance(billing, dict) or billing.get("currency") != "USDC"
                or (billing.get("billing_policy") != policy and not hosted_v1 and not conflicting)
                or not isinstance(billing.get("price_version"), str) or not billing["price_version"].strip()
                or billing.keys() - (_RATES.keys() | {"currency", "billing_policy", "price_version", "reservation_preview_url"})):
            raise ValueError("lyber: unrecognized billing contract")
        prices: dict[str, str] = {}
        for field, target in _RATES.items():
            amount = billing.get(field)
            if target == "input_cache_read" and field not in billing:
                continue
            if type(amount) is not int or amount < 0 or (target != "input_cache_read" and amount == 0):
                raise ValueError(f"lyber: invalid rate for {field}")
            if target == "input_cache_read" and amount > billing["input_micro_usdc_per_million_tokens"]:
                raise ValueError("lyber: cache rate exceeds fresh input rate")
            prices[target] = str(Decimal(amount).scaleb(-12))
        ctx, out = row.get("context_length"), meta.get("max_output_tokens")
        if type(ctx) is not int or type(out) is not int or not 0 < out <= ctx:
            raise ValueError("lyber: invalid model limits")
        if conflicting:
            # Shared discovery retains all-zero rows for immediate disablement
            # but excludes them from the price index and paid-path probes.
            prices = {"prompt": "0", "completion": "0"}
        result.append({"id": model, "name": row.get("name") or model, "pricing": prices,
                       "context_length": ctx, "max_output_tokens": out,
                       "input_modalities": ["text"], "output_modalities": ["text"],
                       "supported_sampling_parameters": ["max_tokens"]})
    return result


CATALOG = DirectOpenAIProvider(DirectOpenAIProviderSpec(
    slug="lyber", base_url="https://api.lyber.ai/v1", api_key_env="LYBER_API_KEY",
    explicit_model_map={}, model_id_resolver=canonical_model_id, normalize_rows=normalize_rows,
    reviewed_unpriced_model_ids=frozenset({"lyber/ergo-abliterated"}),
    canary_max_tokens=256, canary_prompt="Reply with only PONG.", canary_expected_content="PONG",
    canary_require_usage=True, canary_require_message=True, canary_require_model_match=True,
), manifest_path=MANIFEST_PATH)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
