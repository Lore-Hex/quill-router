"""The homepage's night skyline: a building per lab, a window per model.

People choose the models, because the catalog is mostly variants of the same
few. Name, privacy level, providers and prices come from the live catalog, and
unlisted models drop out. ``static/homepage/skyline.js`` draws the result.
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

from trusted_router.catalog import (
    MODELS,
    PROVIDERS,
    endpoint_meets_privacy_requirement,
    endpoints_for_model,
)
from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_TRUSTED,
    PRIVACY_TIER_ZERO_RETENTION,
)
from trusted_router.gateway_confidential_routes import listing_provider
from trusted_router.model_names import clean_model_name

logger = logging.getLogger(__name__)

OTHER_LABS = "More labs"

# Distinct checkpoints can share a catalog title. Give these picks separate
# labels and use the routes listed for each selected ID.
_VARIANT_NAMES = {
    "benthecarman/deepseek-v4.1-flash-1214-uncensored": "DeepSeek V4.1 Flash 1214 Uncensored",
    "lyber/deepseek-v4.1-flash-1214-abliterated": "DeepSeek V4.1 Flash 1214 Abliterated",
    "coralbricks/qwen4-35b-a3b-abliterated": "Qwen4 35B A3B Abliterated",
    "benthecarman/inkling-2-small-uncensored": "Inkling 2 Small Uncensored",
}

# Lab to publisher and models, most wanted first: small screens keep the first few.
# Use full model IDs for picks outside the lab's publisher namespace.
SKYLINE_MODELS: dict[str, tuple[str, str]] = {
    "DeepSeek": ("deepseek", """
        deepseek-v4.1-flash-1214 deepseek-v4.1-flash-1017 deepseek-v4-pro-0813 deepseek-v4-flash-0731
        benthecarman/deepseek-v4.1-flash-1214-uncensored lyber/deepseek-v4.1-flash-1214-abliterated
        deepseek-v4.1-flash deepseek-v4-pro deepseek-v4-flash deepseek-v3.2 deepseek-ocr-2
        deepseek-v4-flash-0731-fast deepseek-v4-flash-vision-exp deepseek-v4.1-flash-1017-fast
        deepseek-v4.1-flash-1214-fast"""),
    "Anthropic": ("anthropic", """
        claude-opus-5.6 claude-fable-5.2 claude-sonnet-5.6 claude-haiku-5.5 claude-opus-5.5 claude-sonnet-5.5
        claude-opus-4.8 claude-sonnet-5 claude-sonnet-4.6 claude-fable-5.1 claude-fable-5 claude-opus-5
        claude-opus-4.7 claude-opus-4.6 claude-opus-4.5 claude-haiku-4.5"""),
    "NVIDIA": ("nvidia", """
        nemotron-3.5-lightning nemotron-3.5-super-vl nemotron-3-ultra-550b-a55b nemotron-3.5-decision-8b"""),
    "Qwen": ("qwen", """
        qwen4-max qwen3.8-27b qwen4-35b-a3b coralbricks/qwen4-35b-a3b-abliterated
        qwen3.6-27b qwen3.6-35b-a3b qwen3.5-397b-a17b
        qwen3-next-80b-a3b-instruct qwen3-coder-next qwen3-30b-a3b-instruct-2507 qwen3.5-27b qwen3-14b
        qwen3.5-35b-a3b qwen3.5-9b qwen3-vl-235b-a22b-instruct qwen3.5-122b-a10b qwen3.8-2.4t-a95b
        qwen3.8-max qwen3-vl-8b-instruct qwen-mt-plus qwen3.6-plus"""),
    "OpenAI": ("openai", """
        gpt-6.3-astra gpt-6.2-sol gpt-6-luna gpt-oss-120b gpt-6.1-sol gpt-oss-20b gpt-4.1-mini gpt-4o gpt-5.2
        gpt-5-mini gpt-6.2-astra gpt-6-sol gpt-5.6-terra"""),
    "Mistral": ("mistralai", """
        mistral-large-4 mistral-5-flash mistral-small-2603 mistral-5-nano mistral-large-2512
        ministral-14b-2512 ministral-8b-2512 ministral-3b-2512 mistral-medium-3.5-128b"""),
    "Z.ai": ("z-ai", """
        glm-5.3 glm-5.3-flash glm-5.4 glm-5.2 glm-5.1 glm-4.7 glm-4.6 glm-5 glm-5.3-flashx"""),
    "Google": ("google", """
        gemini-4-neon gemini-4-carbon gemini-3.8-flash gemma-4-31b-it gemma-4-26b-a4b-it gemini-4-argon
        gemini-4-hydrogen gemini-helium gemma-3-27b-it gemma-3-12b-it gemini-2.5-pro gemini-2.5-flash
        gemini-2.5-flash-lite gemini-3.7-flash gemini-3.6-flash gemini-3.5-flash gemini-3.5-flash-lite
        gemini-3.1-pro-preview gemini-3.1-flash-lite gemini-3-flash-preview"""),
    "Thinking Machines": ("thinkingmachines", """
        inkling-2-small inkling-2-mini inkling-small benthecarman/inkling-2-small-uncensored"""),
    "Moonshot": ("moonshotai", """
        kimi-k3.1-pro kimi-k3 kimi-k3-2-flash kimi-k2.6 kimi-k2.7-code kimi-k2.5 kimi-k3.1-pro-highspeed
        kimi-k2.7-code-highspeed kimi-k2.8-preview"""),
    "Grok": ("x-ai", """
        grok-4.7 grok-4.6 grok-4.5 grok-4.3 grok-4.20 grok-4.20-reasoning grok-4.20-non-reasoning
        grok-4.1-fast-reasoning grok-4.1-fast-non-reasoning"""),
    "Amazon": ("amazon", "ergo"),
    "MiniMax": ("minimax", "minimax-m4 minimax-m3 minimax-m3.1-flash"),
    "Meta": ("meta", """
        muse-spark-1.3 meta-models/muse-spark-open meta-llama/llama-3.3-70b-instruct muse-wonder
        muse-ember-1.1 muse-ember muse-spark-1.2 muse-spark-1.1 meta-llama/llama-4-maverick
        meta-llama/llama-3.1-8b-instruct"""),
    "Reflection": ("reflection", "beam-1.0-501b-a23b beam-1.0"),
    "Xiaomi": ("xiaomi", "mimo-v2.6-pro mimo-v2.6-flash mimo-v2.6-pro-ultraspeed"),
    "IBM": ("ibm-granite", "granite-4.2-8b granite-4.1-8b"),
    "Tencent": ("tencent", "hy4.1-flash hy4 hy4-flash hy3"),
    "StepFun": ("stepfun", "step-5 step-3.7-flash step-5-preview step-3.5-flash"),
    "ByteDance": ("bytedance", """
        seed-2-0-pro-260328 seed-2-0-lite-260428 seed-2-0-mini-260428 seed-2-0-code-preview-260328
        ui-tars-1.5-7b"""),
    OTHER_LABS: ("", """
        cohere/command-a inception/mercury-3 poolside/laguna-s-2.1 upstage/solar-pro4 liquid/lfm2.5-24b-a2b
        swiss-ai/apertus-70b-instruct aleph-alpha/bienenelfe-1 cloudflare/clairic-flash
        ricursiveai/ripple-65b-preview prism-ml/ternary-bonsai-27b hixtube/peanut sakana-ai/fugu-ultra-v1.1
        rekaai/reka-flash-3 perceptron/perceptron-mk1.5 zero-g/0gm-1.0 aion-labs/aion-3.5 aion-labs/aion-3.0
        aion-labs/aion-2.0 bsc-lt/alia-40b-instruct-2601 upstage/solar-mini-4-5 liquid/lfm3-1.7b
        liquid/lfm3-omni-2b liquid/lfm3-vl-2b morph/morph-v3-large morph/morph-v3-fast reka/reka-edge-2603"""),
}
# Fewer than this means the catalog is broken, and a near-empty city would say so.
SKYLINE_MIN_MODELS = 60

_LEVELS = ((3, PRIVACY_TIER_TRUSTED), (2, PRIVACY_TIER_CONFIDENTIAL), (1, PRIVACY_TIER_ZERO_RETENTION))
# Variants that reuse the original's display name but answer differently.
_ALTERED_MODEL = re.compile(r"ablit|uncensor|unrestrict|obliter|heretic|jailbr")
_INPUT_PRICE = "prompt_price_microdollars_per_million_tokens"


def skyline_hero_shown(visitor_fingerprint: str | None) -> bool:
    """Show the skyline to half of homepage visitors, so its effect can be measured.

    Reads the second hex digit of the fingerprint. ``newest_models_shown`` reads the
    first, so each half of one test holds equal parts of the other's halves. Visitors
    we do not measure keep the current hero until the test is decided.
    """
    return visitor_fingerprint is not None and visitor_fingerprint[1] in "01234567"


def skyline_model_ids() -> list[tuple[str, str]]:
    """(lab, model ID) for every pick, in order."""
    return [
        (lab, slug if "/" in slug else f"{publisher}/{slug}")
        for lab, (publisher, slugs) in SKYLINE_MODELS.items()
        for slug in slugs.split()
    ]


def _display_name(name: str) -> str:
    return name.split(": ", 1)[-1].strip()


def _same_name_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _display_name(name).lower())


def _best_routes(model_ids: Iterable[str]) -> list[tuple[int, str, int | None]]:
    """(level, provider name, lowest input price) per provider at each level, strictest then cheapest first."""
    from trusted_router.dashboard import _credits_endpoints, _endpoint_price_values

    prices: dict[tuple[int, str], int | None] = {}
    for model_id in model_ids:
        for endpoint in _credits_endpoints(endpoints_for_model(model_id)):
            slug = listing_provider(endpoint)
            provider = PROVIDERS.get(slug)
            level = next((n for n, tier in _LEVELS if endpoint_meets_privacy_requirement(endpoint, tier)), 0)
            key = (level, provider.name if provider else slug)
            known = _endpoint_price_values([endpoint], _INPUT_PRICE)
            if (lowest := prices.get(key)) is not None:
                known.append(lowest)
            prices[key] = min(known, default=None)
    return sorted(
        ((level, name, price) for (level, name), price in prices.items()),
        key=lambda route: (-route[0], route[2] is None, route[2] or 0, route[1]),
    )


def _build(public_ids: Iterable[str]) -> list[dict[str, Any]]:
    from trusted_router.dashboard import _short_dollars

    listed = set(public_ids) & MODELS.keys()
    # The catalog can list one model under several IDs. Reading them together keeps
    # a window from showing a weaker level than the model really offers.
    same_name = defaultdict(list)
    for model_id in listed:
        if model_id not in _VARIANT_NAMES and not _ALTERED_MODEL.search(model_id):
            same_name[_same_name_key(MODELS[model_id].name)].append(model_id)

    def price(value: int | None) -> str:
        return "" if value is None else _short_dollars(value, digits=2)  # as the homepage table below

    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for lab, model_id in skyline_model_ids():
        if model_id not in listed:
            continue
        name = _VARIANT_NAMES.get(model_id)
        if name is None:
            # Group by the raw name because a cleaned one can carry a seller label.
            raw_name = MODELS[model_id].name
            key = _same_name_key(raw_name)
            route_ids = sorted(same_name.get(key, ()))
            if model_id not in route_ids or key in seen:
                continue
            seen.add(key)
            name = _display_name(clean_model_name(model_id, raw_name))
        else:
            route_ids = [model_id]
        routes = _best_routes(route_ids)
        if not routes:
            continue
        rows = [
            {"level": level, "provider": provider, "price": price(value)}
            for level, provider, value in routes if level >= 2
        ][:3]
        for level in (1, 0):
            weaker = [route for route in routes if route[0] == level]
            if weaker:
                rows.append({"level": level, "providers": len(weaker), "price": price(weaker[0][2])})
        entry = {"name": name, "lab": lab, "level": routes[0][0], "rows": rows}
        if model_id in _VARIANT_NAMES:
            entry["checkpoint_publisher"] = model_id.split("/", 1)[0]
        models.append(entry)
    return models


@lru_cache(maxsize=1)
def _cached(_revision: tuple[int, str]) -> tuple[dict[str, Any], ...]:
    from trusted_router.routes.catalog import _current_catalog_payload

    return tuple(_build(shape["id"] for shape in _current_catalog_payload().shapes))


def skyline_models() -> tuple[dict[str, Any], ...]:
    """What the hero draws, or nothing when the catalog cannot fill a skyline.

    With nothing, the page keeps the current hero, although analysis still counts the
    visitor in the skyline's half. So both ways of getting there are logged.
    """
    from trusted_router.provider_lifecycle import provider_catalog_revision

    try:
        models = _cached(provider_catalog_revision())
    except Exception:  # noqa: BLE001 - a drawing is not worth a 500 on the homepage
        logger.exception("homepage skyline unavailable")
        return ()
    if len(models) < SKYLINE_MIN_MODELS:
        logger.error("homepage skyline has only %d models", len(models))
        return ()
    return models
