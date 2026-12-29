"""Shared nominations. Evidence orders current, eligible Credits routes; it never adds one."""
from __future__ import annotations

import datetime as dt
import json
import math
from collections.abc import Iterable
from typing import Any

from trusted_router.synthetic import long_output as bench

Route = tuple[str, str]
ACTIVE_LIMIT = 30
TRIAL_SAMPLES = 3
MAX_CALL_COST = 2_000_000  # USD 2: a dearer route could never run, and would hold the trial slot.
MIN_RATE = 150
EXCLUDED = {"venice", "openrouter", "trustedrouter", "stealth"}


def observed_leaders(rows: Iterable[dict[str, Any]]) -> list[Route]:
    """Take the best-sampled band per route, never the fastest band."""
    best: dict[Route, tuple[int, float]] = {}
    for row in rows:
        rate, count = row.get("p50_tokens_per_second"), row.get("throughput_sample_count")
        if (type(count) is not int or count < 3 or not isinstance(rate, (int, float))
                or not math.isfinite(rate) or rate <= 0):
            continue
        route = row["provider"], row["model"]
        if route not in best or count > best[route][0]:
            best[route] = count, rate
    return sorted((r for r in best if best[r][1] >= MIN_RATE), key=lambda r: (-best[r][1], r))[:10]


def prepaid_leaders() -> list[Route]:
    from trusted_router import model_ranking

    generated, rows = model_ranking.validate_evidence(json.loads(model_ranking.EVIDENCE_PATH.read_text()))
    if not dt.timedelta(0) <= dt.datetime.now(dt.UTC) - generated < model_ranking.MAX_AGE:
        return []
    return observed_leaders({
        "provider": row["provider"], "model": row["model"],
        "p50_tokens_per_second": (row["tps_milli"] or 0) / 1000,
        "throughput_sample_count": row["throughput_samples"],
    } for row in rows)


def eligible(routes: Iterable[Route]) -> dict[Route, str]:
    """Intersect with the regular text-probe pool before considering labels or scores."""
    from trusted_router.catalog import MODEL_ENDPOINTS

    pool: dict[Route, str] = {}
    for provider, model in routes:
        if provider in EXCLUDED or (provider in bench.PRIVACY_FLOORS and (provider, model) not in bench.ROUTES):
            continue
        endpoint = MODEL_ENDPOINTS.get(f"{model}@{provider}/prepaid")
        cost = bench.projected_cost(provider, model)
        if endpoint and endpoint.upstream_id and cost and cost <= MAX_CALL_COST:
            pool[provider, model] = endpoint.upstream_id
    return pool


def nominees(pool: dict[Route, str], leaders: Iterable[Route]) -> list[Route]:
    """Pay once per provider/native deployment, preferring the existing benchmark ID."""
    fast = sorted(r for r in pool if r[1].lower().endswith(("-fast", "-ultrafast", "-ultra-fast", "-ultra-chat")))
    selected: list[Route] = []
    seen: set[Route] = set()
    for route in (*bench.ROUTES, *leaders, *fast):
        if route not in pool:
            continue
        identity = route[0], pool[route]
        if identity not in seen:
            selected.append(route)
            seen.add(identity)
    return selected


def text_pool() -> dict[Route, str]:
    from trusted_router.synthetic.throughput import _text_routes

    return eligible((p, m) for p, models in _text_routes().items() for m in models)
