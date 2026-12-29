"""GCP managed text editions: exact serving IDs, Open privacy, no substitutions."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx

from scripts.pricing import intake
from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    ModelPrice,
    ProviderPricingResult,
    fetch_catalog_json,
)
from scripts.pricing.openai_catalog import ProviderCanaryRateLimited
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec
from scripts.pricing.providers._metered_chat import verified_stream
from trusted_router.provider_contracts import OPEN_CHAT_EDITIONS, open_edition_model

_PROMPT = "Reply with only PONG."
_OU_PIN = {"routing": {"only": ["openuncensored"], "allow_fallbacks": False}}
_SOURCES = {
    "heabsy": intake.HEABSY,
    "refuseless": intake.CATALOGS["refuseless"],
    "openuncensored": intake.OU + "/" + OPEN_CHAT_EDITIONS["openuncensored"],
    "lebrel": intake.LEBREL,
}
_EXPECTED = {
    "heabsy": "review-required", "refuseless": "overflow-review",
    "openuncensored": "review-required", "lebrel": "standard-list-only",
}


def inventory(slug: str, key: str) -> list[intake.Row]:
    headers = None if slug in {"openuncensored", "lebrel"} else {"Authorization": f"Bearer {key}"}
    response = fetch_catalog_json(intake.CATALOGS[slug], extra_headers=headers, follow_redirects=False)
    return intake._rows(response)


def discover(slug: str, key: str) -> list[intake.Candidate]:
    return list(intake.ADAPTERS[slug](inventory(slug, key)))


def _stream(url: str, key: str, native: str, limit: int) -> bool:
    own = url + "/models" == intake.OU
    payload = {
        "model": native, "stream": True, "stream_options": {"include_usage": True},
        "messages": [{"role": "user", "content": _PROMPT}], "max_tokens": limit,
        **(_OU_PIN if own else {}),
    }
    try:
        response = httpx.post(url + "/chat/completions", headers={"Authorization": f"Bearer {key}"},
                              json=payload, timeout=PROVIDER_FETCH_TIMEOUT, follow_redirects=False)
        if response.status_code == 429:
            raise ProviderCanaryRateLimited()
        if own and (response.headers.get("x-ou-provider") != "openuncensored"
                    or response.headers.get("x-ou-attempts") != "1"
                    or response.headers.get("x-ou-model") != native):
            return False
        return response.status_code == 200 and verified_stream(
            response.text.splitlines(), native, exact_edition=True,
            incremental=url + "/models" == intake.CATALOGS["lebrel"],
        )
    except (httpx.HTTPError, AttributeError, TypeError, ValueError):
        return False


class OpenEditionCatalog(DirectOpenAIProvider):
    def __init__(self, slug: str, name: str, context: int, output: int | None, path: Path) -> None:
        self.native = OPEN_CHAT_EDITIONS[slug]
        self.model = open_edition_model(slug)
        self.name = name
        self.context = context
        self.output = output
        self.joined: dict[str, ModelPrice] = {}
        super().__init__(DirectOpenAIProviderSpec(
            slug=slug, base_url=intake.CATALOGS[slug].removesuffix("/models"),
            api_key_env=slug.upper() + "_API_KEY", catalog_url=intake.CATALOGS[slug],
            catalog_loader=lambda key: inventory(slug, key),
            pricing_source_url=_SOURCES[slug], price_loader=lambda: self.joined,
            explicit_model_map={self.native: self.model}, canary_require_usage=True,
            canary_require_message=True, canary_require_model_match=True, canary_batch_limit=1,
            canary_max_tokens=128, canary_prompt=_PROMPT, canary_expected_content="PONG",
            canary_extra_body=_OU_PIN if slug == "openuncensored" else {}, stream_check=_stream,
        ), manifest_path=path)

    def model_id(self, native_id: str) -> str | None:
        if native_id == self.native:
            return self.model
        # Hold new names in this provider's namespace, never merge with a base
        # checkpoint or infer a variant's price from an alias.
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,188}", native_id):
            return None
        return self.spec.slug + "/" + native_id.replace("/", "--").lower()

    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        slug = self.spec.slug
        self.joined = {}
        pending = {}
        selected: dict[str, Any] | None = None
        inventory_by_id = {row["id"]: row for row in rows}
        for candidate in intake.ADAPTERS[slug](rows):
            native = candidate.native_id
            model = self.model_id(native)
            if model is None:
                continue
            if native != self.native:
                if model in pending or model == self.model:
                    raise ValueError("ambiguous new model identity")
                pending[model] = {
                    "id": model, "upstream_id": native, "routable": False,
                    "routable_reason": "awaiting-gateway-support" if candidate.rates else "awaiting-price",
                    "endpoints": [], "input_modalities": [], "output_modalities": [],
                }
                continue
            rates = candidate.rates
            if candidate.hold != _EXPECTED[slug] or not rates or candidate.source != _SOURCES[slug]:
                raise ValueError(f"{slug}: serving contract or rate unavailable")
            raw = inventory_by_id[native]
            if slug == "heabsy" and raw.get("owned_by") != slug:
                raise ValueError("heabsy: model owner changed")
            if slug in {"lebrel", "openuncensored"} and "text" not in raw.get("input_modalities", []):
                raise ValueError(f"{slug}: text input unavailable")
            if slug == "openuncensored" and raw.get("base_model") != "deepseek-ai/DeepSeek-V4.1-Flash-1214":
                raise ValueError("openuncensored: base model changed")
            if slug != "lebrel" and raw.get("context_length") != self.context:
                raise ValueError(f"{slug}: changed context limit")
            if slug == "refuseless" and raw.get("max_output_tokens") != self.output:
                raise ValueError("refuseless: changed output limit")
            self.joined[model] = ModelPrice(rates.prompt, rates.completion, prompt_cached_micro_per_m=rates.cached)
            selected = {"id": native, "name": self.name, "context_length": self.context,
                        "input_modalities": ["text"], "output_modalities": ["text"]}
            if self.output is not None:
                selected["max_output_tokens"] = self.output
        if selected is None:
            raise ValueError(f"{slug}: missing authorized edition")
        result = super()._price_rows(api_key, catalog_url, [selected])
        self.discovered_rows[self.model]["supported_parameters"] = ["max_tokens"]
        self.discovered_rows.update(pending)
        return result
