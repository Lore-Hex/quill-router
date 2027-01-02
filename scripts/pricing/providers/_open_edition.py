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
# Keep aligned with the gateway's ouFunctionEdition. Other editions and
# relay hosts have not passed both automatic and forced function checks.
_OU_FUNCTION_EDITIONS = {
    "nemochonk-nano-95b-a7b-uncensored",
    "nemochonk-nano-95b-a7b-uncensored-thinking",
}
_SOURCES = {
    "heabsy": intake.HEABSY,
    "refuseless": intake.CATALOGS["refuseless"],
    "openuncensored": intake.OU,
    "lebrel": intake.LEBREL,
}
_EXPECTED = {
    "heabsy": "review-required", "refuseless": "overflow-review",
    "openuncensored": "review-required", "lebrel": "standard-list-only",
}
_NOT_DIRECT = {"third-party", "no-direct-chat", "unconfirmed-host"}


def inventory(slug: str, key: str) -> list[intake.Row]:
    headers = None if slug in {"openuncensored", "lebrel"} else {"Authorization": f"Bearer {key}"}
    response = fetch_catalog_json(intake.CATALOGS[slug], extra_headers=headers, follow_redirects=False)
    return intake._rows(response)


def discover(slug: str, key: str) -> list[intake.Candidate]:
    return list(intake.ADAPTERS[slug](inventory(slug, key)))


def _own_host(response: httpx.Response, native: str) -> bool:
    return (response.headers.get_list("x-ou-provider") == ["openuncensored"]
            and response.headers.get_list("x-ou-attempts") == ["1"]
            and response.headers.get_list("x-ou-model") == [native])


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
        if own and not _own_host(response, native):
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
        self._hosting_holds: dict[str, str] = {}
        super().__init__(DirectOpenAIProviderSpec(
            slug=slug, base_url=intake.CATALOGS[slug].removesuffix("/models"),
            api_key_env=slug.upper() + "_API_KEY", catalog_url=intake.CATALOGS[slug],
            catalog_loader=lambda key: inventory(slug, key),
            pricing_source_url=_SOURCES[slug], price_loader=lambda: self.joined,
            explicit_model_map={self.native: self.model}, canary_require_usage=True,
            canary_require_message=True, canary_require_model_match=True, canary_batch_limit=6,
            canary_max_tokens=256, canary_prompt=_PROMPT, canary_expected_content="PONG",
            canary_renamed=True, stream_check=_stream,
            canary_extra_body=_OU_PIN if slug == "openuncensored" else {},
        ), manifest_path=path)

    def model_id(self, native_id: str) -> str | None:
        model = open_edition_model(self.spec.slug, native_id)
        if model:
            return model
        # Retain unsupported inventory for coverage, never for dispatch.
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,188}", native_id):
            return None
        return self.spec.slug + "/" + native_id.replace("/", "--").lower()

    def _canary_options(self, native_id: str) -> dict[str, Any]:
        def check(response: httpx.Response, payload: dict[str, Any]) -> bool:
            choices = payload.get("choices")
            if self.spec.slug == "openuncensored" and not _own_host(response, native_id):
                return False
            return ("error" not in payload and isinstance(choices, list)
                    and len(choices) == 1 and isinstance(choices[0], dict)
                    and choices[0].get("finish_reason") == "stop"
                    and all(isinstance(obj, dict) and obj.get("usage_estimated", False) is False
                            for obj in (payload, payload.get("ou", {}), payload.get("usage", {}))))

        return {**super()._canary_options(native_id), "receipt_check": check}

    def _operator_holds(self, prices: dict[str, ModelPrice]) -> dict[str, str]:
        # Apply hosting policy even if the mass-prune guard keeps the old inventory.
        return {**self._hosting_holds, **super()._operator_holds(prices)}

    def _chat(self, raw: intake.Row, candidate: intake.Candidate) -> intake.Row | None:
        slug = self.spec.slug
        native = candidate.native_id
        context = candidate.context if slug == "lebrel" else raw.get("context_length")
        output = candidate.output if slug == "lebrel" else raw.get("max_output_tokens")
        if native == self.native:
            source = f"{intake.OU}/{native}" if slug == "openuncensored" else _SOURCES[slug]
            if (candidate.hold != _EXPECTED[slug] or not candidate.rates or candidate.source != source
                    or (slug == "openuncensored"
                    and raw.get("base_model") != "deepseek-ai/DeepSeek-V4.1-Flash-1214")):
                raise ValueError(f"{slug}: serving contract or rate unavailable")
            if slug == "lebrel" and context is None and output is None:
                context, output = self.context, self.output
            if context != self.context or (self.output is not None and output != self.output):
                raise ValueError(f"{slug}: changed launch limits")
        # Re-evaluate hosting on every refresh, including already healthy IDs.
        # A listed price or a successful response is not proof of a direct offer.
        if (candidate.hold != _EXPECTED[slug] or not candidate.rates or not open_edition_model(slug, native)
                or raw.get("type", "chat") not in ("chat", "text")
                or raw.get("modality", "text") != "text"
                or raw.get("available", True) is not True
                or (slug == "heabsy" and raw.get("owned_by") != slug)
                or (slug == "refuseless" and output is None)
                or type(context) is not int or context <= 0
                or (output is not None and (type(output) is not int or not 0 < output <= context))):
            return None
        for field in ("input_modalities", "output_modalities"):
            default = [] if field == "input_modalities" and slug in {"lebrel", "openuncensored"} else ["text"]
            values = raw.get(field, default)
            if not isinstance(values, list) or "text" not in values:
                return None
        name = self.name if native == self.native else candidate.name or native
        row: intake.Row = {"id": native, "name": name, "context_length": context,
                           "input_modalities": ["text"], "output_modalities": ["text"]}
        if output is not None:
            row["max_output_tokens"] = output
        return row

    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        slug = self.spec.slug
        self.joined.clear()
        self._hosting_holds.clear()
        self.upstream_id_map.clear()
        pending: dict[str, intake.Row] = {}
        selected: list[intake.Row] = []
        function_models: set[str] = set()
        inventory_by_id = {row["id"]: row for row in rows}
        for candidate in intake.ADAPTERS[slug](rows):
            native = candidate.native_id
            model = self.model_id(native)
            if model is None:
                continue
            if model in pending or model in self.joined:
                raise ValueError("ambiguous new model identity")
            if candidate.hold in _NOT_DIRECT:
                self._hosting_holds[model] = "partner-hosted"
                chat = None
            else:
                chat = self._chat(inventory_by_id[native], candidate)
            rates = candidate.rates
            if not chat or not rates:
                if native == self.native and model not in self._hosting_holds:
                    raise ValueError(f"{slug}: launch contract changed")
                pending[model] = {
                    "id": model, "upstream_id": native, "routable": False,
                    "routable_reason": self._hosting_holds.get(
                        model, "awaiting-gateway-support" if candidate.rates else "awaiting-price"
                    ),
                    "endpoints": [], "input_modalities": [], "output_modalities": [],
                }
                continue
            self.joined[model] = ModelPrice(rates.prompt, rates.completion, prompt_cached_micro_per_m=rates.cached)
            selected.append(chat)
            if slug == "openuncensored" and native in _OU_FUNCTION_EDITIONS and candidate.supports_tools:
                function_models.add(model)
        if self.model not in self.joined and self.model not in self._hosting_holds:
            raise ValueError(f"{slug}: missing authorized edition")
        result = super()._price_rows(api_key, catalog_url, selected)
        for model, row in self.discovered_rows.items():
            row["supported_parameters"] = ["max_tokens"]
            # A healthy, unchanged ID skips the canary and inherits routability
            # in the manifest writer. Never grant routability here.
            if model in function_models and row.get("routable") is not False:
                row["supported_parameters"].extend(("tools", "tool_choice"))
        self.discovered_rows.update(pending)
        return result
