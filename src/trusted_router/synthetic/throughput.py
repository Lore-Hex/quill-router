"""Deterministic route selection and spend bounds for sustained benchmarks."""

from __future__ import annotations

import datetime as dt
import json
import time
from collections import defaultdict
from collections.abc import Callable
from functools import lru_cache
from itertools import zip_longest
from typing import Any

from trusted_router import refreshed_data
from trusted_router.provider_contracts import (
    DEEPSEEK_FLASH_1214,
    MAPLE_UNCENSORED_1214_MODEL_ID,
    OPENAI_ULTRAFAST_BASE_MODELS,
)
from trusted_router.synthetic import fast_routes, peanut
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
    DEEPSEEK_FLASH_1214,
    # Measure each serving tier and fine-tune under its own exact ID.
    DEEPSEEK_FLASH_1214 + "-fast",
    DEEPSEEK_FLASH_1214 + "-ultrafast",
    DEEPSEEK_FLASH_1214 + "-us",
    DEEPSEEK_FLASH_1214 + "-ultra",
    DEEPSEEK_FLASH_1214 + "-ultra-chat",
    MAPLE_UNCENSORED_1214_MODEL_ID,
    "lyber/deepseek-v4.1-flash-1214-abliterated",
    "x-ai/grok-4.7",
    "qwen/qwen4-max",
    "minimax/minimax-m4",
)
THROUGHPUT_ANCHOR_ROUTES = (
    ("wafer", DEEPSEEK_FLASH_1214),
    ("pearl", DEEPSEEK_FLASH_1214),
    ("engy", DEEPSEEK_FLASH_1214),
    ("sail-research", DEEPSEEK_FLASH_1214),
    ("openai", "openai/gpt-6-luna"),
    ("anthropic", "anthropic/claude-haiku-5.5"),
    ("cerebras", "openai/gpt-oss-120b"),
    ("fireworks", DEEPSEEK_FLASH_1214 + "-ultrafast"),
    ("fireworks", "moonshotai/kimi-k3.1-pro-ultrafast"),
    ("fireworks", "z-ai/glm-5.3-flash-ultrafast"),
    # One fixed slot per local route, not an additional long-output probe.
    *sorted(peanut.ROUTES),
)
# All callable hosts matter for comparisons of the same weights.
THROUGHPUT_ALL_HOSTS_MODELS = (
    DEEPSEEK_FLASH_1214,
    "deepseek/deepseek-v4.1-flash",
    "deepseek/deepseek-v4-pro",
    "openai/gpt-oss-120b",
    "z-ai/glm-5.3-flash",
    "qwen/qwen4-35b-a3b",
    "moonshotai/kimi-k3.1-pro",
    "z-ai/glm-5.4",
    "minimax/minimax-m4",
)
# The live sweep does not use the optional hot tier. Include its reviewed
# comparisons in the regular sweep without buying extra turns for them.
THROUGHPUT_COMPARISON_MODELS = tuple(dict.fromkeys((*THROUGHPUT_ALL_HOSTS_MODELS, *THROUGHPUT_ANCHOR_MODELS)))

# Reviewed catalog slugs. Groq has no current catalog manifest/callable route.
# Current measured top-ten providers are included independently below.
THROUGHPUT_FAST_PROVIDERS = ("cerebras", "sambanova")
# Top alias models by route_key; older alias members stay in the full tier.
THROUGHPUT_HOT_POPULAR_LIMIT = 24
THROUGHPUT_HOT_LIMIT = 220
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
    # Only the sustained benchmark gets the additional reviewed Featherless
    # comparisons. Do not expand uptime probes or unserved-route price holds.
    candidates = rotation_candidates(
        include_task_input=False, extra_featherless_models=frozenset(THROUGHPUT_COMPARISON_MODELS),
    )
    for provider, models in candidates.items():
        for model in models:
            item = MODELS.get(model)
            # Each Ultrafast call costs up to $0.60. Uptime checks still cover them.
            if (item and offers_chat(item) and not item.hidden_public_metadata
                    and model not in OPENAI_ULTRAFAST_BASE_MODELS
                    and item.output_modalities == ("text",)):
                pool.setdefault(provider, []).append(model)
    return pool


def throughput_candidates(*, limit: int | None = THROUGHPUT_SWEEP_LIMIT) -> list[tuple[str, str]]:
    """Order eligible routes once. No traffic weighting or extra turns."""
    if limit is not None and limit <= 0:
        return []

    pool = _text_routes()
    routes = [(provider, model) for provider, models in pool.items() for model in models]
    if not routes:
        return []

    route_key = _route_key(routes)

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
    # Promote current fast deployments within the same sweep. Keep the
    # provider, used-route, comparison and rotating-tail guarantees intact.
    nominations = fast_routes.nominees(fast_routes.eligible(routes), fast_routes.prepaid_leaders())
    protected = set(selected) | {r for r in routes if r[1] in THROUGHPUT_COMPARISON_MODELS}
    room = max(0, _fixed_slots(THROUGHPUT_SWEEP_LIMIT) - len(protected))
    selected.extend([r for r in nominations if r not in protected][:room])
    # Reserve space in the regular sweep for every callable comparison host.
    # Defer only the excess first-host picks, not provider anchors or used routes.
    comparisons: dict[str, list[tuple[str, str]]] = {m: [] for m in THROUGHPUT_COMPARISON_MODELS}
    reserved = set(selected) | {route for route in ordered if route[1] in comparisons}
    fixed = _fixed_slots(THROUGHPUT_SWEEP_LIMIT)
    deferred = []
    covered = {model for _, model in selected}
    for route in ordered:
        if route[1] not in covered:
            if route in reserved or len(reserved) < fixed:
                selected.append(route)
                reserved.add(route)
            else:
                deferred.append(route)
            covered.add(route[1])

    # Protect comparisons before generic alias-ranked repeats. Interleave
    # additional hosts so one large family cannot consume all remaining slots.
    taken = set(selected)
    for route in ordered:
        if route[1] in comparisons and route not in taken:
            comparisons[route[1]].append(route)
    for layer in zip_longest(*comparisons.values()):
        selected.extend(route for route in layer if route is not None)
    return list(dict.fromkeys([*selected, *deferred, *ordered]))[:limit]


def _fixed_slots(size: int) -> int:
    return size - max(1, size // 5)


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
    fixed = _fixed_slots(size)
    tail_size = len(inventory) - fixed
    offset = (sweep * (size - fixed)) % tail_size
    # Interleave lanes so similarly ranked hosts are not probed in bursts.
    return [
        inventory[i if i < fixed else fixed + (i - fixed + offset) % tail_size]
        for i in range(tick, size, ticks)
    ]


def _route_key(
    routes: list[tuple[str, str]],
) -> Callable[[tuple[str, str]], tuple[int, int, int, int, int, str, str]]:
    """Share precisely the same route ordering across both tiers."""
    from trusted_router.provider_ranking import measured_provider_rank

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

    return route_key


def throughput_hot_candidates(*, limit: int = THROUGHPUT_HOT_LIMIT) -> list[tuple[str, str]]:
    """Reviewed hot tier, capped in anchor, popular, all-host, fast-host order."""
    from trusted_router.provider_ranking import measured_provider_rank

    if limit <= 0:
        return []
    pool = rotation_candidates(include_task_input=False)
    routes = sorted({(provider, model) for provider, models in pool.items() for model in models})
    route_key = _route_key(routes)
    importance = _model_importance(routes)
    by_model: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
    for route in sorted(routes, key=route_key):
        by_model[route[1]].append(route)
    # Reviewed routes and one route per popular model come first, so the
    # all-host comparisons (which can each have 20+ hosts) never crowd them out.
    selected = [route for route in THROUGHPUT_ANCHOR_ROUTES if route in routes]
    selected.extend(by_model[model][0] for model in THROUGHPUT_ANCHOR_MODELS if by_model[model])
    popular = sorted(
        (model for model in by_model if by_model[model] and importance.get(model, 0) >= 1_000),
        key=lambda model: route_key(by_model[model][0]),
    )[:THROUGHPUT_HOT_POPULAR_LIMIT]
    selected.extend(by_model[model][0] for model in popular)
    selected.extend(route for model in THROUGHPUT_ALL_HOSTS_MODELS for route in by_model[model])
    comparison_models = set(THROUGHPUT_ALL_HOSTS_MODELS) | set(THROUGHPUT_ANCHOR_MODELS) | set(popular)
    for provider in sorted(pool):
        if provider not in THROUGHPUT_FAST_PROVIDERS and not 0 <= measured_provider_rank(provider, "throughput") < 10:
            continue
        provider_routes = sorted((route for route in routes if route[0] == provider), key=route_key)
        selected.extend(route for route in provider_routes if route[1] in comparison_models)
        selected.extend(provider_routes[:1])
    return list(dict.fromkeys(selected))[:limit]


def choose_throughput_targets(
    candidates: list[tuple[str, str]],
    *,
    hot_candidates: list[tuple[str, str]] | None = None,
    routes_per_run: int = 1,
    hot_per_run: int = 0,
    now_epoch_seconds: float | None = None,
    interval_seconds: int = THROUGHPUT_INTERVAL_SECONDS,
) -> list[tuple[str, str]]:
    """Advance independent exact slot rotations, coalescing overlapping probes.

    A shared hot/full slot is measured once for both tiers, without advancing
    either cursor: backfilling would bias coverage and invalidate spend bounds.
    Empty tiers donate their slots to the other tier.
    """
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")
    if routes_per_run < 1 or not 0 <= hot_per_run <= routes_per_run:
        raise ValueError("require routes_per_run >= 1 and 0 <= hot_per_run <= routes_per_run")
    hot = hot_candidates or []
    hot_count = hot_per_run if hot else 0
    if not candidates and hot:
        hot_count = routes_per_run
    now = time.time() if now_epoch_seconds is None else now_epoch_seconds
    slot = int(now // interval_seconds)
    selected: list[tuple[str, str]] = []
    for tier, count in ((hot, hot_count), (candidates, routes_per_run - hot_count)):
        if tier:
            selected.extend(tier[(slot * count + j) % len(tier)] for j in range(count))
    return list(dict.fromkeys(selected))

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
    routes_per_run: int = 1,
    sweep_limit: int | None = None,
) -> int:
    """Conservative full-cap monthly spend for the scheduled route rotation."""
    if not candidates or days <= 0 or sweep_limit == 0 or routes_per_run <= 0:
        return 0
    if interval_seconds <= 0 or (sweep_limit is not None and sweep_limit < 0):
        raise ValueError("interval_seconds, routes_per_run and sweep_limit must be positive")

    from trusted_router.money import token_cost_microdollars

    costs = []
    for provider, model in candidates:
        prices = credits_endpoint_prices(provider, model)
        if prices is None:
            costs.append(0)
            continue
        prompt_price, completion_price = prices
        costs.append(
            token_cost_microdollars(input_tokens, prompt_price)
            + token_cost_microdollars(output_tokens, completion_price)
        )

    invocations = days * 24 * 60 * 60 // interval_seconds * routes_per_run
    if sweep_limit is None:
        return sum(costs) * ((invocations + len(costs) - 1) // len(costs))

    # Bound both partial edge sweeps, then charge the rotating slots for
    # complete passes through the tail plus its most expensive remainder.
    size = min(sweep_limit, len(costs), THROUGHPUT_SWEEP_LIMIT)
    fixed = _fixed_slots(size)
    sweeps = (invocations + size - 1) // size + 1
    tail = costs[fixed:]
    passes, remainder = divmod(sweeps * (size - fixed), len(tail))
    return (sweeps * sum(costs[:fixed]) + passes * sum(tail)
            + sum(sorted(tail, reverse=True)[:remainder]))


def projected_monthly_schedule_cost_microdollars(
    candidates: list[tuple[str, str]],
    hot_candidates: list[tuple[str, str]],
    *,
    routes_per_run: int = 6,
    hot_per_run: int = 5,
    interval_seconds: int = 300,
) -> int:
    """Full 512-token cap, rounding each tier up to complete cycles.

    Double-count shared slots conservatively; the actual probes coalesce them.
    """
    if routes_per_run < 1 or not 0 <= hot_per_run <= routes_per_run:
        raise ValueError("invalid tier counts")
    hot_count = hot_per_run if hot_candidates else 0
    if not candidates and hot_candidates:
        hot_count = routes_per_run
    return sum(
        projected_monthly_cost_microdollars(tier, interval_seconds=interval_seconds, routes_per_run=count)
        for tier, count in ((hot_candidates, hot_count), (candidates, routes_per_run - hot_count))
    )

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
    from trusted_router.gateway_confidential_routes import local_gateway_endpoint

    endpoints = [
        effective_endpoint(endpoint)
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.catalog_is_current()
        and (local_gateway_endpoint(endpoint) if (provider, model) in peanut.ROUTES else endpoint.provider == provider)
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
    paths = [
        refreshed_data.DIRECTORY / "openrouter_snapshot.json",
        *sorted(refreshed_data.PROVIDER_MODELS.glob("*.json")),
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
