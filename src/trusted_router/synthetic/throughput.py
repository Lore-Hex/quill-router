"""Deterministic route selection and spend bounds for sustained benchmarks."""

from __future__ import annotations

import datetime as dt
import json
import time
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from trusted_router.synthetic.probes import rotation_candidates

_RECENT_MODEL_COUNT = 24
_RECENT_MODEL_BONUS = 5_000
_RECENT_MODEL_STEP = 50
# Keep a cross-family baseline in the sustained benchmark while each
# model is callable. Catalog growth must not silently crowd these comparison
# anchors out, and a real retirement must not freeze the whole refresh.
# Route anchors ensure customer comparisons measure specific hosts regularly,
# even when another provider would win the model-level anchor's scoring.
THROUGHPUT_ANCHOR_MODELS = (
    "anthropic/claude-opus-5.5",
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-haiku-5.5",
    "openai/gpt-6.2-sol",
    "openai/gpt-6-luna",
    "openai/gpt-oss-120b",
    "google/gemini-4-argon",
    "google/gemma-4-31b-it",
    "moonshotai/kimi-k3.1-pro",
    "z-ai/glm-5.4",
    "z-ai/glm-5.3-flash",
    "deepseek/deepseek-v4-pro",
    "deepseek/deepseek-v4.1-flash-1017",
    "x-ai/grok-4.7",
    "qwen/qwen4-max",
    "minimax/minimax-m4",
)
THROUGHPUT_ANCHOR_ROUTES = (
    ("wafer", "deepseek/deepseek-v4.1-flash-1017"),
    ("pearl", "deepseek/deepseek-v4.1-flash-1017"),
    ("engy", "deepseek/deepseek-v4.1-flash-1017"),
    ("sail-research", "deepseek/deepseek-v4.1-flash-1017"),
    ("openai", "openai/gpt-6-luna"),
    ("anthropic", "anthropic/claude-haiku-5.5"),
    ("cerebras", "openai/gpt-oss-120b"),
)
THROUGHPUT_INTERVAL_SECONDS = 60
THROUGHPUT_SWEEP_LIMIT = 800
THROUGHPUT_BATCH_LIMIT = 4


def _used_routes() -> set[tuple[str, str]]:
    """Presence, not volume, in the reviewed seven-day non-synthetic Credits export."""
    from trusted_router import model_ranking

    generated, rows = model_ranking.validate_evidence(json.loads(model_ranking.EVIDENCE_PATH.read_text()))
    if not dt.timedelta(0) <= dt.datetime.now(dt.UTC) - generated < model_ranking.MAX_AGE:
        return set()
    return {(row["provider"], row["model"]) for row in rows}


def _text_routes() -> dict[str, list[str]]:
    from trusted_router.catalog import MODELS, offers_chat

    # A text benchmark must not trigger an image, decision or task API.
    pool: dict[str, list[str]] = {}
    for provider, models in rotation_candidates(include_task_input=False).items():
        for model in models:
            item = MODELS.get(model)
            if (item and offers_chat(item) and not item.hidden_public_metadata
                    and item.output_modalities == ("text",)):
                pool.setdefault(provider, []).append(model)
    return pool


def throughput_candidates(*, limit: int | None = THROUGHPUT_SWEEP_LIMIT) -> list[tuple[str, str]]:
    """Order eligible routes once. No traffic weighting or extra turns."""
    if limit is not None and limit <= 0:
        return []

    from trusted_router.provider_ranking import measured_provider_rank

    pool = _text_routes()
    routes = [(provider, model) for provider, models in pool.items() for model in models]
    if not routes:
        return []

    importance = _model_importance(routes)
    releases = _model_release_epochs()
    prices = {route: credits_endpoint_prices(*route) or (2**63 - 1, 2**63 - 1) for route in routes}

    def route_key(route: tuple[str, str]) -> tuple[int, int, int, int, int, str, str]:
        provider, model = route
        prompt_price, completion_price = prices[route]
        return (
            -importance.get(model, 0),
            -releases.get(model, 0),
            measured_provider_rank(provider, "throughput"),
            completion_price,
            prompt_price,
            model,
            provider,
        )

    selected: list[tuple[str, str]] = []
    # Preserve provider breadth even when one popular model has many hosts.
    for provider in sorted(pool):
        provider_routes = [(provider, model) for model in pool[provider]]
        if provider_routes:
            selected.append(min(provider_routes, key=route_key))

    # Pin the reviewed hosts before model anchors and score-based filling.
    for anchor in THROUGHPUT_ANCHOR_ROUTES:
        if anchor in routes and anchor not in selected:
            selected.append(anchor)

    # Preserve one route for each reviewed comparison anchor. Use the same
    # deterministic scoring as the main selection so provider choice remains
    # stable, and skip anchors that no longer have a callable Credits route.
    for model in THROUGHPUT_ANCHOR_MODELS:
        model_routes = [route for route in routes if route[1] == model]
        if model_routes:
            anchor = min(model_routes, key=route_key)
            if anchor not in selected:
                selected.append(anchor)

    # After reviewed anchors, prioritize actual utility. Take one host per
    # distinct model before extra alternatives, using alias utility, recency
    # and provider rank as tie breakers. Traffic can never add a duplicate.
    ordered = sorted(routes, key=route_key)
    used = _used_routes()
    selected.extend(route for route in ordered if route in used)
    covered = {model for _, model in selected}
    for route in ordered:
        if route[1] not in covered:
            selected.append(route)
            covered.add(route[1])
    return list(dict.fromkeys([*selected, *ordered]))[:limit]


def throughput_batch(
    inventory: list[tuple[str, str]],
    *,
    limit: int,
    batch_size: int,
    interval_seconds: int,
    now_epoch_seconds: float | None = None,
) -> list[tuple[str, str]]:
    """One visit per selected route per sweep, with bounded rotating overflow."""
    if interval_seconds <= 0 or not 1 <= batch_size <= THROUGHPUT_BATCH_LIMIT:
        raise ValueError("invalid throughput interval_seconds or batch_size")
    size = min(len(inventory), limit, THROUGHPUT_SWEEP_LIMIT)
    if size <= 0:
        return []
    now = time.time() if now_epoch_seconds is None else now_epoch_seconds
    ticks = (size + batch_size - 1) // batch_size
    sweep, tick = divmod(int(now // interval_seconds), ticks)
    # Reserve the last fifth for a continuous rotation through the long tail.
    # This also covers new/quiet routes below the usage export's privacy floor.
    fixed = size - max(1, size // 5)
    tail_size = len(inventory) - fixed
    offset = (sweep * (size - fixed)) % tail_size
    # Interleave lanes so similarly ranked hosts are not probed in bursts.
    return [
        inventory[i if i < fixed else fixed + (i - fixed + offset) % tail_size]
        for i in range(tick, size, ticks)
    ]


def choose_throughput_target(
    candidates: list[tuple[str, str]],
    *,
    now_epoch_seconds: float | None = None,
    interval_seconds: int = THROUGHPUT_INTERVAL_SECONDS,
) -> tuple[str, str] | None:
    """Choose one route by scheduler time slot, giving exact round-robin coverage."""
    if not candidates:
        return None
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")
    now = time.time() if now_epoch_seconds is None else now_epoch_seconds
    slot = int(now // interval_seconds)
    return candidates[slot % len(candidates)]


def projected_monthly_cost_microdollars(
    candidates: list[tuple[str, str]],
    *,
    input_tokens: int = 64,
    output_tokens: int = 512,
    interval_seconds: int = THROUGHPUT_INTERVAL_SECONDS,
    days: int = 30,
    batch_size: int = 1,
    sweep_limit: int | None = None,
) -> int:
    """Conservative full-cap monthly spend for the scheduled route rotation."""
    if not candidates or days <= 0 or sweep_limit == 0:
        return 0
    if interval_seconds <= 0 or batch_size <= 0 or (sweep_limit is not None and sweep_limit < 0):
        raise ValueError("interval_seconds, batch_size and sweep_limit must be positive")

    from trusted_router.money import token_cost_microdollars

    costs = []
    for provider, model in candidates:
        prices = credits_endpoint_prices(provider, model)
        if prices is None:
            continue
        prompt_price, completion_price = prices
        costs.append(
            token_cost_microdollars(input_tokens, prompt_price)
            + token_cost_microdollars(output_tokens, completion_price)
        )

    # Charge the most expensive possible set for every sweep, even though
    # the rotating slots normally visit a different subset on each pass.
    size = min(sweep_limit or len(candidates), len(candidates))
    ticks = (size + batch_size - 1) // batch_size
    invocations = days * 24 * 60 * 60 // interval_seconds
    cycles = (invocations + ticks - 1) // ticks
    return sum(sorted(costs, reverse=True)[:size]) * cycles


def _model_importance(routes: list[tuple[str, str]]) -> dict[str, int]:
    from trusted_router.catalog import META_MODEL_IDS, meta_candidate_models

    scores: defaultdict[str, int] = defaultdict(int)

    def concrete_models(model_id: str, seen: frozenset[str]) -> list[str]:
        if model_id in seen:
            return []
        next_seen = frozenset((*seen, model_id))
        concrete: list[str] = []
        for model in meta_candidate_models(model_id):
            if model.id in META_MODEL_IDS:
                concrete.extend(concrete_models(model.id, next_seen))
            else:
                concrete.append(model.id)
        return list(dict.fromkeys(concrete))

    for alias in sorted(META_MODEL_IDS):
        for index, model_id in enumerate(concrete_models(alias, frozenset())):
            scores[model_id] += 1_000 + max(0, 100 - index)

    active_models = {model for _, model in routes}
    recent_models = sorted(
        active_models,
        key=lambda model: (-_model_release_epochs().get(model, 0), model),
    )[:_RECENT_MODEL_COUNT]
    for index, model_id in enumerate(recent_models):
        scores[model_id] += _RECENT_MODEL_BONUS - index * _RECENT_MODEL_STEP
    return dict(scores)


def credits_endpoint_prices(provider: str, model: str) -> tuple[int, int] | None:
    from trusted_router.catalog import MODEL_ENDPOINTS, effective_endpoint

    endpoints = [
        effective_endpoint(endpoint)
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.catalog_is_current()
        and endpoint.provider == provider
        and endpoint.model_id == model
        and endpoint.usage_type == "Credits"
    ]
    if not endpoints:
        return None
    endpoint = min(
        endpoints,
        key=lambda item: (
            item.completion_price_microdollars_per_million_tokens,
            item.prompt_price_microdollars_per_million_tokens,
            item.id,
        ),
    )
    return (
        endpoint.prompt_price_microdollars_per_million_tokens,
        endpoint.completion_price_microdollars_per_million_tokens,
    )


@lru_cache(maxsize=1)
def _model_release_epochs() -> dict[str, int]:
    """Read optional release timestamps from catalog snapshot/manifests."""
    data_root = Path(__file__).resolve().parents[1] / "data"
    paths = [
        data_root / "openrouter_snapshot.json",
        *sorted((data_root / "provider_models").glob("*.json")),
    ]
    releases: dict[str, int] = {}
    for path in paths:
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for row in payload.get("models") or []:
            if not isinstance(row, dict):
                continue
            model_id = str(row.get("id") or "")
            if not model_id:
                continue
            epoch = _release_epoch(row.get("created") or row.get("created_at"))
            if epoch > releases.get(model_id, 0):
                releases[model_id] = epoch
    return releases


def _release_epoch(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        pass
    if not value:
        return 0
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return int(parsed.timestamp())
