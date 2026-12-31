"""Subquadratic (SubQ) authenticated inventory joined to official Markdown pricing."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    ModelPrice,
    ProviderPricingResult,
    fetch_html,
)
from scripts.pricing.manifest import apply_canary_results, models_requiring_canary
from scripts.pricing.providers._direct_openai import DirectOpenAIProviderSpec
from scripts.pricing.providers._metered_chat import stream_check
from scripts.pricing.providers._reviewed_catalog import ReviewedCatalog, usd_per_million
from trusted_router import refreshed_data
from trusted_router.provider_contracts import SUBQ_MODELS, SUBQ_SNAP_1_3, SUBQ_SNAP_NATIVE
from trusted_router.provider_manifest_policy import SUBQ_SALE_ENDS_AT, is_subq_sale_row

SLUG = "subquadratic"
MANIFEST_STALE_FALLBACK = True
BASE_URL = "https://api.subq.ai/v1"
URL = BASE_URL + "/models"
PRICING_URL = "https://docs.subq.ai/markdown/using-the-api/models.md"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "subquadratic.json"

CHAT_MODELS = {
    "subq-savant-1.4": "subquadratic/subq-savant-1.4",
    "subq-savant-1.5": "subquadratic/subq-savant-1.5",
}
SNAP_NATIVE = SUBQ_SNAP_NATIVE
SNAP_MODEL = SUBQ_SNAP_1_3
MODELS = dict(SUBQ_MODELS)

# Retired model IDs listed in SubQ's docs and /models; excluded alongside -latest aliases.
RETIRED_IDS = frozenset({
    "subq-snap-1.1",
    "subq-snap-1.2",
    "subq-snap-preview",
    "subq-preview",
    "subq-1p2-medium",
})

# 50% off launch sale runs until 2027-01-03 17:00 PST (UTC-8) = 2027-01-04T01:00:00Z.
SALE_ENDS_AT = SUBQ_SALE_ENDS_AT

_SAVANT_SALE = (50_000, 5_000, 250_000)
_SAVANT_LIST = (100_000, 10_000, 500_000)
_SNAP_SALE = 20_000
_SNAP_LIST = 40_000


def _is_savant_sale_price(price: ModelPrice | None) -> bool:
    if price is None or not price.tiers:
        return False
    tier = price.tiers[0]
    return (
        tier.prompt_micro_per_m < _SAVANT_LIST[0]
        or (tier.prompt_cached_micro_per_m is not None and tier.prompt_cached_micro_per_m < _SAVANT_LIST[1])
        or tier.completion_micro_per_m < _SAVANT_LIST[2]
    )


def _is_snap_sale_price(price: ModelPrice | None) -> bool:
    return price is not None and price.prompt_micro_per_m < _SNAP_LIST

_CANARY_PROMPT = "Reply with only PONG."
# Savant rejects any temperature other than 1; omit temperature from advertised parameters.
_SAVANT_PARAMETERS = [
    "tools",
    "tool_choice",
    "max_tokens",
    "max_completion_tokens",
    "reasoning",
    "reasoning_effort",
    "include_reasoning",
    "structured_outputs",
    "response_format",
]
_SAVANT_FEATURES = [
    "function-calling",
    "reasoning",
    "reasoning-effort",
    "structured-outputs",
    "response-format",
]
_SAVANT_DISPLAY_NAMES = {
    "subq-savant-1.4": "SubQ Savant 1.4",
    "subq-savant-1.5": "SubQ Savant 1.5",
}
_PRICE_CLAUSE_RE = re.compile(
    r"^(Text input|Image input|Cached input|Output|Web search)\s*\(([^()]+)\)$"
)
_RATE_VALUE_RE = re.compile(r"^\$([0-9]{1,5}(?:\.[0-9]{1,6})?)\s*/\s*1M tokens$")
# SubQ charges for a search only when a request turns on its own search tool, on
# the Responses API. The gateway sends it Chat Completions with function tools
# only (validateFunctionToolsOnly), so this charge is read and not used.
_SEARCH_VALUE_RE = re.compile(r"^\$[0-9]{1,5}(?:\.[0-9]{1,6})?\s*/\s*query$")


def is_ignored_native(native_id: str) -> bool:
    return native_id in RETIRED_IDS or native_id.endswith("-latest")


def _parse_pricing_clauses(line: str, native: str) -> dict[str, str]:
    clauses: dict[str, str] = {}
    for raw_part in line.split(","):
        part = raw_part.strip()
        match = _PRICE_CLAUSE_RE.fullmatch(part)
        if match is None:
            raise ValueError(f"subquadratic: malformed pricing clause for {native}: {part!r}")
        axis, value = match.group(1), match.group(2).strip()
        if axis in clauses:
            raise ValueError(f"subquadratic: duplicate pricing axis {axis!r} for {native}")
        if axis == "Web search" and _SEARCH_VALUE_RE.fullmatch(value) is None:
            raise ValueError(f"subquadratic: unsupported {axis} unit/rate for {native}: {value!r}")
        clauses[axis] = value
    return clauses


def _parse_dollar_rate(raw: str, native: str, axis: str) -> int:
    match = _RATE_VALUE_RE.fullmatch(raw)
    if match is None:
        raise ValueError(f"subquadratic: unsupported {axis} unit/rate for {native}: {raw!r}")
    return usd_per_million(match.group(1))


def parse_prices(
    markdown: str,
    now: datetime,
) -> tuple[dict[str, ModelPrice], datetime | None]:
    """Parse per-version pricing lines from docs.subq.ai/.../models.md.

    Accepts only the exact reviewed sale or list tariff for each version.
    Never publishes the sale price at or after ``SALE_ENDS_AT`` even if the
    page still displays the sale rates.
    """
    if now.tzinfo is None:
        raise ValueError("subquadratic: clock must be timezone-aware")
    now_utc = now.astimezone(UTC)
    sections = re.split(r"(?m)^##\s+", markdown)
    prices: dict[str, ModelPrice] = {}
    any_on_sale = False
    for section in sections[1:]:
        model_ids = re.findall(r"(?m)^-\s+Model ID:\s*`([^`]+)`\s*$", section)
        if not model_ids:
            continue
        if len(model_ids) != 1:
            raise ValueError("subquadratic: ambiguous Model ID in section")
        native = model_ids[0].strip()
        if native not in MODELS:
            continue
        model_id = MODELS[native]
        if model_id in prices:
            raise ValueError(f"subquadratic: duplicate pricing section for {native}")
        pricing_lines = re.findall(r"(?m)^-\s+Pricing:\s*(.+?)\s*$", section)
        if len(pricing_lines) != 1:
            raise ValueError(f"subquadratic: missing or duplicate Pricing line for {native}")
        clauses = _parse_pricing_clauses(pricing_lines[0], native)
        if native in CHAT_MODELS:
            if not {"Text input", "Cached input", "Output"} <= clauses.keys():
                raise ValueError(f"subquadratic: incomplete Savant pricing for {native}")
            prompt = _parse_dollar_rate(clauses["Text input"], native, "Text input")
            cached = _parse_dollar_rate(clauses["Cached input"], native, "Cached input")
            output = _parse_dollar_rate(clauses["Output"], native, "Output")
            if "Image input" in clauses:
                _parse_dollar_rate(clauses["Image input"], native, "Image input")
            tariff = (prompt, cached, output)
            if tariff == _SAVANT_SALE:
                if now_utc < SALE_ENDS_AT:
                    any_on_sale = True
                    prices[model_id] = ModelPrice(prompt, output, prompt_cached_micro_per_m=cached)
                else:
                    p, c, o = _SAVANT_LIST
                    prices[model_id] = ModelPrice(p, o, prompt_cached_micro_per_m=c)
            elif tariff == _SAVANT_LIST:
                prices[model_id] = ModelPrice(prompt, output, prompt_cached_micro_per_m=cached)
            else:
                raise ValueError(f"subquadratic: unreviewed Savant tariff {tariff!r} for {native}")
        elif native == SNAP_NATIVE:
            if "Cached input" in clauses or not {"Text input", "Output"} <= clauses.keys():
                raise ValueError(f"subquadratic: unsupported Snap pricing axes for {native}")
            if clauses["Output"] != "Free":
                raise ValueError(f"subquadratic: Snap output must be Free, got {clauses['Output']!r}")
            prompt = _parse_dollar_rate(clauses["Text input"], native, "Text input")
            if "Image input" in clauses:
                _parse_dollar_rate(clauses["Image input"], native, "Image input")
            if prompt == _SNAP_SALE:
                if now_utc < SALE_ENDS_AT:
                    any_on_sale = True
                    prices[model_id] = ModelPrice(_SNAP_SALE, 0)
                else:
                    prices[model_id] = ModelPrice(_SNAP_LIST, 0)
            elif prompt == _SNAP_LIST:
                prices[model_id] = ModelPrice(_SNAP_LIST, 0)
            else:
                raise ValueError(f"subquadratic: unreviewed Snap tariff {prompt!r}")
    missing = sorted(set(MODELS.values()) - prices.keys())
    if missing:
        raise ValueError(f"subquadratic: missing pricing for {', '.join(missing)}")
    return prices, (SALE_ENDS_AT if any_on_sale else None)


def _probe_snap(key: str) -> bool:
    try:
        response = httpx.post(
            BASE_URL + "/systemone",
            headers={"Authorization": "Bearer " + key},
            json={
                "model": SNAP_NATIVE,
                "store": False,
                "state": "The sky is blue.",
                "questions": {
                    "blue": {
                        "type": "noul",
                        "instructions": "Is the sky blue?",
                    }
                },
            },
            timeout=PROVIDER_FETCH_TIMEOUT,
            follow_redirects=False,
        )
        if response.status_code != 200:
            return False
        body = response.json()
        usage = body["usage"]
        noul = body["answers"]["blue"]["noul"]
        return (
            body["model"] == SNAP_NATIVE
            and type(usage["input_tokens"]) is int
            and usage["input_tokens"] > 0
            and usage["output_tokens"] == 0
            and type(noul) in (int, float)
            and 0.0 <= float(noul) <= 1.0
        )
    except (httpx.HTTPError, ValueError, TypeError, KeyError, OverflowError):
        return False


class SubquadraticCatalog(ReviewedCatalog):
    def __init__(
        self,
        spec: DirectOpenAIProviderSpec,
        *,
        manifest_path: Any,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(spec, manifest_path=manifest_path)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._snap_price: ModelPrice | None = None
        self._pricing_valid_until: datetime | None = None
        self._pending_holds: dict[str, str] = {}

    def _is_ignored_native(self, native_id: str) -> bool:
        return is_ignored_native(native_id)

    def _operator_holds(self, prices: dict[str, ModelPrice]) -> dict[str, str]:
        return {**self._pending_holds, **super()._operator_holds(prices)}

    def _joined_prices(self) -> dict[str, ModelPrice]:
        prices, self._pricing_valid_until = parse_prices(fetch_html(PRICING_URL), self._clock())
        self._snap_price = prices.pop(SNAP_MODEL, None)
        return prices

    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        self._snap_price = None
        self._pricing_valid_until = None
        self._pending_holds = {}
        result = super()._price_rows(api_key, catalog_url, rows)
        for mid, row in self.discovered_rows.items():
            if mid not in MODELS.values():
                self._pending_holds[mid] = row.get("routable_reason", "awaiting-price")
        return result

    def _price_reviewed_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        chat: list[dict[str, Any]] = []
        has_snap = False
        for item in rows:
            native = item["id"]
            if native == SNAP_NATIVE:
                has_snap = True
                continue
            chat.append({
                "id": native,
                "name": _SAVANT_DISPLAY_NAMES[native],
                "context_length": 4_000_000,
                "input_modalities": ["text"],
                "output_modalities": ["text"],
            })
        result = super()._price_reviewed_rows(api_key, catalog_url, chat)
        for mid in CHAT_MODELS.values():
            row_out = self.discovered_rows.get(mid)
            if row_out is None:
                continue
            row_out["supported_parameters"] = list(_SAVANT_PARAMETERS)
            row_out["supported_features"] = list(_SAVANT_FEATURES)
            row_out["supports_reasoning"] = True
            row_out["pricing_valid_until"] = (
                SALE_ENDS_AT.isoformat() if _is_savant_sale_price(result.prices.get(mid)) else None
            )
        if has_snap and self._snap_price is not None:
            result.price_index_model_ids = frozenset(result.prices)
            result.prices[SNAP_MODEL] = self._snap_price
            self.discovered_rows[SNAP_MODEL] = {
                "id": SNAP_MODEL,
                "upstream_id": SNAP_NATIVE,
                "title": SNAP_NATIVE,
                "display_name": "SubQ Snap 1.3",
                "model_type": "decision",
                "endpoints": ["decide"],
                "input_modalities": ["text"],
                "output_modalities": ["decision"],
                "context_length": 393_216,
                "supported_features": [],
                "supported_sampling_parameters": [],
                "pricing_source": PRICING_URL,
                "pricing_valid_until": (
                    SALE_ENDS_AT.isoformat() if _is_snap_sale_price(self._snap_price) else None
                ),
                "status": 1,
                "routable": True,
            }
            if SNAP_MODEL not in self.spec.operator_hold_reasons and models_requiring_canary(
                self.manifest_path, {SNAP_MODEL},
            ):
                apply_canary_results(
                    self.discovered_rows,
                    checked_model_ids={SNAP_MODEL},
                    healthy_model_ids={SNAP_MODEL} if _probe_snap(api_key) else set(),
                )
        return result

    def write_provider_manifest(
        self,
        result: ProviderPricingResult,
        *,
        pricing_source_url: str | None = None,
        qualified_fixed_image_prices: dict[str, dict[str, int]] | None = None,
    ) -> list[str]:
        before = self.manifest_path.read_bytes() if self.manifest_path.exists() else None
        notes = super().write_provider_manifest(
            result,
            pricing_source_url=pricing_source_url,
            qualified_fixed_image_prices=qualified_fixed_image_prices,
        )
        if before == self.manifest_path.read_bytes():
            # A guarded/no-op write must not extend an old promotion's lifetime.
            return notes
        raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        # Sale deadlines are row-scoped: each sale row carries its own
        # pricing_valid_until, each list-price row has none, and kept rows
        # (1st-miss or operator-hold-only) keep their own. If an older manifest
        # had a top-level deadline, copy it onto any kept sale row lacking one
        # before removing the top-level key.
        if "pricing_valid_until" in raw:
            top_deadline = raw.pop("pricing_valid_until")
            for row in raw.get("models") or ():
                if (
                    isinstance(row, dict)
                    and is_subq_sale_row(row)
                    and row.get("pricing_valid_until") is None
                ):
                    row["pricing_valid_until"] = top_deadline
            self.manifest_path.write_text(
                json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        return notes


CATALOG = SubquadraticCatalog(
    DirectOpenAIProviderSpec(
        slug=SLUG,
        base_url=BASE_URL,
        api_key_env="SUBQ_API_KEY",
        explicit_model_map=MODELS,
        namespace_unqualified=SLUG,
        pricing_source_url=PRICING_URL,
        canary_max_tokens=512,
        canary_expected_content="PONG",
        canary_prompt=_CANARY_PROMPT,
        canary_require_usage=True,
        canary_require_message=True,
        canary_require_model_match=True,
        canary_batch_limit=4,
        stream_check=lambda url, token, mid, limit: stream_check(
            url, token, mid, limit, prompt=_CANARY_PROMPT,
        ),
    ),
    manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
