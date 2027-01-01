"""Reusable fail-closed adapter for provider-owned OpenAI-compatible catalogs."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scripts.pricing.base import (
    ModelPrice,
    ProviderPricingResult,
    validate,
)
from scripts.pricing.base import (
    fetch_catalog_json as fetch_json,
)
from scripts.pricing.manifest import (
    apply_canary_results,
    hourly_canary_window,
    models_requiring_canary,
    write_discovered_chat_manifest,
)
from scripts.pricing.model_ids import mapped_or_canonical_model_id
from scripts.pricing.openai_catalog import (
    ProviderCanaryRateLimited,
    discover_available_priced_chat_catalog,
    discover_openai_chat_catalog,
    probe_openai_chat,
)

IncludeRow = Callable[[dict[str, Any]], bool]
NormalizeRows = Callable[[list[dict[str, Any]]], list[dict[str, Any]]]
PriceLoader = Callable[[], dict[str, ModelPrice]]
CatalogLoader = Callable[[str], list[dict[str, Any]]]


def positive_chat_prices(prices: dict[str, ModelPrice]) -> dict[str, ModelPrice]:
    """Keep only routes whose every tier charges both token directions."""

    return {
        model_id: price
        for model_id, price in prices.items()
        if all(
            tier.prompt_micro_per_m > 0 and tier.completion_micro_per_m > 0 for tier in price.tiers
        )
    }


@dataclass(frozen=True)
class DirectOpenAIProviderSpec:
    slug: str
    base_url: str
    api_key_env: str | tuple[str, ...]
    explicit_model_map: dict[str, str]
    namespace_unqualified: str | None = None
    model_id_resolver: Callable[[str], str | None] | None = None
    expected_models: tuple[str, ...] = ()
    preserve_unpriced_model_ids: frozenset[str] = frozenset()
    catalog_url: str | None = None
    pricing_source_url: str | None = None
    static_prices: dict[str, ModelPrice] = field(default_factory=dict)
    price_loader: PriceLoader | None = None
    catalog_loader: CatalogLoader | None = None
    include: IncludeRow | None = None
    normalize_rows: NormalizeRows | None = None
    # Operator safety holds are applied after every canary. Keeping them in
    # the shared fetcher prevents a healthy PONG from making a deliberately
    # dark route live during a refactor or manifest rebuild.
    operator_hold_reasons: dict[str, str] = field(default_factory=dict)
    # Exact reviewed retirements may quarantine retained rows, not erase them.
    confirmed_disabled_model_ids: frozenset[str] = frozenset()
    # Reviewed missing-price cases stay classified without freezing unrelated
    # providers. A fresh price removes this hold, but still requires a canary.
    reviewed_unpriced_model_ids: frozenset[str] = frozenset()
    canary_max_tokens: int = 16
    canary_model_max_tokens: dict[str, int] = field(default_factory=dict)
    canary_expected_content: str | None = None
    canary_require_usage: bool = False
    canary_require_message: bool = False
    canary_require_model_match: bool = False
    stream_check: Callable[[str, str, str, int], bool] | None = None
    canary_batch_limit: int | None = None
    canary_model_busy_code: str | None = None
    canary_require_visible_content: bool = False
    canary_endpoint_path: str = "/chat/completions"
    canary_extra_body: dict[str, Any] = field(default_factory=dict)
    canary_prompt: str = "Reply PONG"
    # Also ask a route that is on sale whose upstream ID is another than the
    # published one: what passed was the other. For a list with one row a model.
    canary_renamed: bool = False


def _catalog_rows(payload: object, *, slug: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = next(
            (value for key in ("data", "models") if isinstance((value := payload.get(key)), list)),
            None,
        )
    else:
        rows = None
    if not isinstance(rows, list):
        raise RuntimeError(f"{slug}: model catalog has no data/models list")
    return [row for row in rows if isinstance(row, dict)]


class DirectOpenAIProvider:
    """Own one provider's discovery state without duplicating network policy."""

    def __init__(self, spec: DirectOpenAIProviderSpec, *, manifest_path: Path) -> None:
        if spec.static_prices and spec.price_loader is not None:
            raise ValueError(f"{spec.slug}: configure static_prices or price_loader, not both")
        self.spec = spec
        self.manifest_path = manifest_path
        self.upstream_id_map = {
            model_id: native_id for native_id, model_id in spec.explicit_model_map.items()
        }
        self.discovered_rows: dict[str, dict[str, Any]] = {}
        self._fetched = False

    @property
    def api_key_envs(self) -> tuple[str, ...]:
        value = self.spec.api_key_env
        return (value,) if isinstance(value, str) else value

    def model_id(self, native_id: str) -> str | None:
        """Apply the exact normalization policy used by this refresher."""

        value = native_id.strip()
        if not value:
            return None
        mapped = self.spec.explicit_model_map.get(value)
        if mapped is not None:
            return mapped
        if self.spec.model_id_resolver is not None:
            return self.spec.model_id_resolver(value)
        if self.spec.namespace_unqualified and "/" not in value:
            return f"{self.spec.namespace_unqualified}/{value.casefold()}"
        return mapped_or_canonical_model_id(value, {})

    def _api_key(self) -> str | None:
        return next(
            (value for env_name in self.api_key_envs if (value := os.environ.get(env_name))),
            None,
        )

    def _joined_prices(self) -> dict[str, ModelPrice] | None:
        if self.spec.price_loader is not None:
            prices = self.spec.price_loader()
            if not prices:
                raise RuntimeError(f"{self.spec.slug}: price loader returned no prices")
            return prices
        return self.spec.static_prices or None

    def _operator_holds(self, prices: dict[str, ModelPrice]) -> dict[str, str]:
        return {
            **{
                model: "price-unavailable"
                for model in self.spec.reviewed_unpriced_model_ids
                if model not in prices
            },
            **self.spec.operator_hold_reasons,
        }

    def fetch(self) -> ProviderPricingResult:
        self._fetched = False
        api_key = self._api_key()
        if not api_key:
            raise RuntimeError(
                f"{self.spec.slug}: one of {self.api_key_envs!r} is required for discovery"
            )
        catalog_url = self.spec.catalog_url or f"{self.spec.base_url.rstrip('/')}/models"
        if self.spec.catalog_loader is None:
            payload = fetch_json(
                catalog_url,
                extra_headers={"Authorization": f"Bearer {api_key}"},
            )
            rows = _catalog_rows(payload, slug=self.spec.slug)
        else:
            rows = self.spec.catalog_loader(api_key)
        result = self._price_rows(api_key, catalog_url, rows)
        self._fetched = True
        return result

    def _canary_options(self, native_id: str) -> dict[str, Any]:
        return {"extra_body": self.spec.canary_extra_body}

    def _probe_model(self, model_id: str, api_key: str) -> bool:
        passed = probe_openai_chat(
            base_url=self.spec.base_url,
            api_key=api_key,
            model=self.upstream_id_map[model_id],
            max_tokens=self.spec.canary_model_max_tokens.get(model_id, self.spec.canary_max_tokens),
            expected_content=self.spec.canary_expected_content,
            require_usage=self.spec.canary_require_usage,
            require_message=self.spec.canary_require_message,
            **({"require_model_match": True} if self.spec.canary_require_model_match else {}),
            **({"stop_on_rate_limit": True} if self.spec.canary_batch_limit is not None else {}),
            **({"require_visible_content": True} if self.spec.canary_require_visible_content else {}),
            endpoint_path=self.spec.canary_endpoint_path,
            prompt=self.spec.canary_prompt,
            **self._canary_options(self.upstream_id_map[model_id]),
        )
        if passed and self.spec.stream_check is not None:
            passed = self.spec.stream_check(
                self.spec.base_url, api_key, self.upstream_id_map[model_id], self.spec.canary_max_tokens,
            )
        return passed

    def _price_rows(
        self, api_key: str, catalog_url: str, rows: list[dict[str, Any]],
    ) -> ProviderPricingResult:
        if self.spec.normalize_rows is not None:
            rows = self.spec.normalize_rows(rows)

        explicit_model_map = dict(self.spec.explicit_model_map)
        for row in rows:
            native_id = row.get("id")
            if not isinstance(native_id, str):
                continue
            model_id = self.model_id(native_id)
            if model_id is not None:
                explicit_model_map.setdefault(native_id, model_id)

        joined_prices = self._joined_prices()

        if joined_prices is not None:
            discovered = discover_available_priced_chat_catalog(
                rows,
                prices=joined_prices,
                explicit_map=explicit_model_map,
                upstream_id_map=self.upstream_id_map,
                include=self.spec.include,
                preserve_unpriced_model_ids=(
                    self.spec.preserve_unpriced_model_ids | self.spec.reviewed_unpriced_model_ids
                ),
            )
            prices = {
                model_id: joined_prices[model_id]
                for model_id in discovered
                if model_id in joined_prices
            }
        else:
            prices, discovered = discover_openai_chat_catalog(
                rows,
                explicit_map=explicit_model_map,
                upstream_id_map=self.upstream_id_map,
                include=self.spec.include,
            )
        if not prices:
            raise RuntimeError(f"{self.spec.slug}: no priced chat models discovered")

        prices = positive_chat_prices(prices)
        if not prices:
            raise RuntimeError(
                f"{self.spec.slug}: no chat model has positive input and output prices"
            )

        for model_id, row in discovered.items():
            native_id = row.get("upstream_id")
            if isinstance(native_id, str):
                self.upstream_id_map.setdefault(model_id, native_id)

        operator_holds = self._operator_holds(prices)
        checked = models_requiring_canary(
            self.manifest_path,
            (set(discovered) & set(prices)) - operator_holds.keys(),
            **({"upstream_ids": {model_id: row["upstream_id"] for model_id, row in discovered.items()}}
               if self.spec.canary_renamed else {}),
        )
        # A preserved unpriced row has never passed a paid-path canary.
        if self.spec.preserve_unpriced_model_ids:
            checked |= models_requiring_canary(
                self.manifest_path,
                (set(discovered) & set(prices) & self.spec.preserve_unpriced_model_ids)
                - operator_holds.keys(),
                failure_reason="awaiting-price",
            )
        if self.spec.reviewed_unpriced_model_ids:
            checked |= models_requiring_canary(
                self.manifest_path,
                (set(discovered) & set(prices) & self.spec.reviewed_unpriced_model_ids)
                - operator_holds.keys(),
                failure_reason="price-unavailable",
            )
        limit = self.spec.canary_batch_limit
        scheduled = checked if limit is None else hourly_canary_window(checked, limit=limit)
        attempted: set[str] = set()
        healthy: set[str] = set()
        for model_id in scheduled:
            try:
                passed = self._probe_model(model_id, api_key)
            except ProviderCanaryRateLimited as exc:
                # A model-only throttle defers this ID, never counts it as a pass.
                if self.spec.canary_model_busy_code and exc.code == self.spec.canary_model_busy_code:
                    continue
                break
            attempted.add(model_id)
            if passed:
                healthy.add(model_id)
        deferred = checked - attempted
        if deferred:
            apply_canary_results(
                discovered, checked_model_ids=deferred, healthy_model_ids=(),
                failure_reason="awaiting-canary",
            )
        apply_canary_results(
            discovered,
            checked_model_ids=attempted,
            healthy_model_ids=healthy,
        )
        for model_id, reason in operator_holds.items():
            row = discovered.get(model_id)
            if row is None:
                continue
            row["routable"] = False
            row["routable_reason"] = reason
        self.discovered_rows = discovered

        errors = validate(prices, list(self.spec.expected_models))
        if errors:
            raise RuntimeError("; ".join(errors))
        result = ProviderPricingResult(
            slug=self.spec.slug,
            prices=prices,
            source="api",
            fetched_url=self.spec.pricing_source_url or catalog_url,
            notes=[
                f"discovered {len(prices)} priced chat models",
                f"canaried {len(attempted)} new or unhealthy routes; {len(healthy)} passed",
                *([f"{len(deferred)} candidates remain held pending a canary"] if deferred else []),
            ],
        )
        return result

    def write_provider_manifest(
        self, result: ProviderPricingResult, *, pricing_source_url: str | None = None,
        qualified_fixed_image_prices: dict[str, dict[str, int]] | None = None,
    ) -> list[str]:
        if not self._fetched:
            raise RuntimeError(f"{self.spec.slug}: fetch must succeed before writing manifest")
        return write_discovered_chat_manifest(
            result,
            manifest_path=self.manifest_path,
            discovered_rows=self.discovered_rows,
            source_url=self.spec.catalog_url or f"{self.spec.base_url.rstrip('/')}/models",
            pricing_source_url=pricing_source_url or self.spec.pricing_source_url,
            operator_hold_reasons=self._operator_holds(result.prices),
            confirmed_disabled_ids=self.spec.confirmed_disabled_model_ids,
            qualified_fixed_image_prices=qualified_fixed_image_prices,
        )
