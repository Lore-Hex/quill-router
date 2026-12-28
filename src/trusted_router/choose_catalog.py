"""Compact, endpoint-scoped data contract for the public model picker.

The full OpenRouter-compatible catalog intentionally contains rich endpoint
metadata and is too large for a marketing-page dependency. This module emits
only the facts the picker needs, while preserving the exact provider,
credential path, privacy tier, and integer microdollar price for every route.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

from trusted_router import model_ranking, refreshed_data
from trusted_router.catalog import (
    ADVANCED_MODEL_ID,
    ADVISOR_MODEL_ID,
    AUTO_MODEL_ID,
    CHEAP_MODEL_ID,
    CONFIDENTIAL_MODEL_ID,
    E2E_MODEL_ID,
    EFFICIENT_MODEL_ID,
    EU_MODEL_ID,
    FAST_MODEL_ID,
    FRONTIER_MODEL_ID,
    LIBERTY_4_1_MODEL_ID,
    META_MODEL_IDS,
    MODELS,
    ORCHESTRATION_PRIMITIVE_MODEL_IDS,
    PRIVACY_TIER_LABELS,
    PROFESSIONAL_MODEL_ID,
    PROMETHEUS_4_0_MODEL_ID,
    PROVIDERS,
    ROUTING_MODEL_ALIAS_TARGETS,
    ROUTING_MODEL_MIN_PRIVACY_TIERS,
    SYNTH_MODEL_ID,
    TIER_MODEL_ORDERS,
    TRUSTED_MODEL_ID,
    VERIFIED_MODEL_ID,
    ZDR_MODEL_ID,
    ZEUS_3_0_MODEL_ID,
    Model,
    ModelEndpoint,
    endpoint_confidential_compute,
    endpoint_e2ee,
    endpoint_privacy_tier,
    endpoint_provider_policy_url,
    endpoint_stores_content,
    endpoint_zero_data_retention,
    endpoints_for_model,
    meta_candidate_models,
    model_open_weights,
    model_to_openrouter_shape,
    offers_chat,
)
from trusted_router.catalog_aliases import model_display_name
from trusted_router.decision_model_page import (
    decision_model_hosts,
    decision_sample_cost,
    dedicated_decision_models,
)
from trusted_router.gateway_confidential_routes import listing_provider
from trusted_router.homepage import public_catalog_claim
from trusted_router.measured import (
    SPEED_MODEL_LABELS,
    SPEED_VARIANTS,
    TASK_OUTPUT_TOKENS,
    measured_snapshot,
    route_timing,
)
from trusted_router.provider_contracts import PEANUT_ID, WALNUT_ID
from trusted_router.seo_meta import provider_link_rel
from trusted_router.storage_models import utcnow

_ROUTE_IDS = (
    AUTO_MODEL_ID,
    FAST_MODEL_ID,
    CHEAP_MODEL_ID,
    *TIER_MODEL_ORDERS,
    EU_MODEL_ID,
    ZDR_MODEL_ID,
    E2E_MODEL_ID,
    VERIFIED_MODEL_ID,
    CONFIDENTIAL_MODEL_ID,
    SYNTH_MODEL_ID,
    ADVISOR_MODEL_ID,
    TRUSTED_MODEL_ID,
)

_ROUTE_DESCRIPTIONS = {
    AUTO_MODEL_ID: (
        "Ranks configured model candidates and rolls over across healthy providers. "
        "No upstream privacy floor is implied."
    ),
    FAST_MODEL_ID: (
        "A short list of fast models, ordered by measured output speed, with fallback. "
        "No upstream privacy floor is implied."
    ),
    CHEAP_MODEL_ID: (
        "Chooses from the lowest-cost paid candidates. No upstream privacy floor is implied."
    ),
    FRONTIER_MODEL_ID: (
        "Fixed SOTA model pool with ordered fallback. No upstream privacy floor is implied."
    ),
    ADVANCED_MODEL_ID: (
        "Fixed advanced model pool with ordered fallback. No upstream privacy floor is implied."
    ),
    PROFESSIONAL_MODEL_ID: (
        "Fixed professional model pool with ordered fallback. No upstream privacy floor is implied."
    ),
    EFFICIENT_MODEL_ID: (
        "Fixed efficient model pool with ordered fallback. No upstream privacy floor is implied."
    ),
    EU_MODEL_ID: (
        "Prefers EU-focused providers. Use the EU regional API hostname when gateway region "
        "also matters."
    ),
    ZDR_MODEL_ID: "Enforces a zero-retention or stronger provider endpoint for every attempt.",
    E2E_MODEL_ID: (
        "Requires verified provider confidential compute, end-to-end encryption and explicit zero data retention."
    ),
    VERIFIED_MODEL_ID: (
        "Preferred name for the same verified compute, provider-E2EE and explicit-ZDR route pool."
    ),
    CONFIDENTIAL_MODEL_ID: (
        "Verified Confidential requires attested provider compute, end-to-end encryption "
        "and an explicit zero data retention commitment."
    ),
    TRUSTED_MODEL_ID: (
        "Trusted limits Verified Confidential routes to operators reviewed for physical "
        "security and reliability. Every fallback stays in this tier."
    ),
    SYNTH_MODEL_ID: (
        "Runs a model panel, judge, and synthesizer. Every inner inference call is billable."
    ),
    ADVISOR_MODEL_ID: (
        "Runs a worker with optional advisor calls. Every inner inference call is billable."
    ),
}

# These are ordinal routing tiers, not independent benchmark scores.
_PICKER_TIERS = (EFFICIENT_MODEL_ID, PROFESSIONAL_MODEL_ID, ADVANCED_MODEL_ID, FRONTIER_MODEL_ID)

# Assume the lowest level for client tests. Not an index or benchmark result.
_CLIENT_TEST_MODELS = {PEANUT_ID, WALNUT_ID}

# Index membership comes from NYTE's export_grade_members.py. Use exact IDs,
# not prefix matches. The picker can also classify workers outside the traded
# basket; these grades never change routing aliases or Pool eligibility.
_PICKER_SUPPLEMENT = {
    "minimax/minimax-m4": 2,
    "google/gemma-4-31b-it": 2,
    "xiaomi/mimo-v2.6-pro": 2,
    "cohere/command-r7b-12-2024": 1,
    "google/gemma-4-26b-a4b-it": 1,
    "upstage/solar-mini-4-5": 1,
    "inception/mercury-3": 1,
}

# Only the intelligence axis is shared. These IDs are NOT interchangeable
# endpoints. In particular, an uncensored variant still needs its own timings.
_PICKER_GRADE_VARIANTS = {
    # The original V4.1 Flash checkpoint (deepseek/deepseek-v4.1-flash and its -fast
    # route) is scored separately from 1017 and graded by the index itself.
    "deepseek/deepseek-v4.1-flash-1017": (
        "deepseek/deepseek-v4.1-flash-p",
        "deepseek/deepseek-v4.1-flash-dst",
        "deepseek/deepseek-v4-1-flash",
        "deepseek/deepseek-v4-1-flash-1017",
        "deepseek/deepseek-v4-1-flash-uncensored",
        "deepseek/deepseek-v4-1-flash-1017-uncensored",
        "deepseek/deepseek-v4p1-flash",
        "deepseek/deepseek-v4p1-flash-spot",
        "deepseek/deepseek-v4p1-flash-us-spot",
        "deepseek/deepseek-v4p1-flash-1017",
        "deepseek/deepseek-v4p1-flash-1017-spot",
        "deepseek/deepseek-v4p1-flash-1017-us-spot",
        "deepseek/deepseek-v4p1-flash-1017-flex",
        "deepseek/deepseek-v4p1-flash-1017-flex-spot",
        "coralbricks/deepseek-v4.1-flash",
        "coralbricks/deepseek-v4.1-flash-value",
        "coralbricks/deepseek-v4.1-flash-abliterated",
        "coralbricks/deepseek-v4.1-flash-abliterated-value",
        "dealignai/deepseek-v4.1-flash-1017-uncensored",
        "dealignai/deepseek-v4.1-flash-1017-uncensored-fp8",
        "lyber/deepseek-v4.1-flash-1017-abliterated",
    ),
    "amazon/ergo": (
        "lyber/ergo-abliterated",
        "coralbricks/amazon-ergo-1.0",
        "coralbricks/amazon-ergo-1.0-value",
    ),
    "z-ai/glm-5.3-flash": (
        "dealignai/glm-5.3-flash-uncensored",
        "z-ai/glm-5-3-flash-uncensored",
        "fortanix/glm-5.3-flash",
    ),
    "qwen/qwen3.8-27b": (
        "huihui-ai/huihui-qwen3.8-27b-abliterated",
        "orcarouter/qwen-3.8-27b-uncensored",
        "orcarouter/qwen3.8-27b-uncensored",
    ),
    "qwen/qwen4-35b-a3b": ("lyber/qwen4-35b-a3b-abliterated",),
    "thinkingmachines/inkling-2-small": ("benthecarman/inkling-2-small-uncensored",),
    "inclusionai/ling-3.2-flash": ("lyber/ling-3.2-flash-abliterated",),
    "tencent/hy4": ("lyber/hy4-abliterated",),
}


@cache
def _picker_grades() -> dict[str, int]:
    source = Path(__file__).parent / "data" / "grade_members.json"
    members = json.loads(source.read_text(encoding="utf-8"))["grades"]
    grades = dict(_PICKER_SUPPLEMENT)
    for level, tier in enumerate(_PICKER_TIERS, start=1):
        for model_id in TIER_MODEL_ORDERS[tier]:
            grades.setdefault(model_id, level)
        for model_id in members[tier.split("/")[1]]:
            grades[model_id] = level
    for variant, (base, _) in SPEED_VARIANTS.items():
        if base in grades:
            grades.setdefault(variant, grades[base])
    for model_id in _CLIENT_TEST_MODELS:
        grades.setdefault(model_id, 1)
    for base, variants in _PICKER_GRADE_VARIANTS.items():
        if base in grades:
            for variant in variants:
                grades.setdefault(variant, grades[base])
    # The rolling ID can change families without changing its spelling.
    rolling = MODELS.get("deepseek/deepseek-flash")
    if rolling and rolling.name == "DeepSeek V4.1 Flash (rolling)" and "deepseek/deepseek-v4.1-flash" in grades:
        grades.setdefault(rolling.id, grades["deepseek/deepseek-v4.1-flash"])
    return grades


@cache
def _load_route_evidence() -> tuple[datetime, list[dict[str, Any]]]:
    # The reviewed evidence file is pinned for the lifetime of a release.
    return model_ranking.validate_evidence(json.loads(model_ranking.EVIDENCE_PATH.read_text()))


def _fresh_evidence(now: datetime) -> list[dict[str, Any]]:
    generated, rows = _load_route_evidence()
    return rows if timedelta(0) <= now - generated < model_ranking.MAX_AGE else []


@cache
def _picker_benchmarks() -> tuple[dict[str, float], dict[str, date]]:
    # Only the attributed Epoch subset belongs in the public picker.
    root = Path(__file__).parent / "data"
    snapshot = json.loads((refreshed_data.DIRECTORY / "openrouter_snapshot.json").read_text(encoding="utf-8"))
    releases = {
        row["id"]: datetime.fromtimestamp(row["created"], tz=UTC).date()
        for row in snapshot["models"]
        if isinstance(row.get("created"), int) and 0 < row["created"] < 10_000_000_000
    }
    scores: dict[str, float] = {}
    for model_id, (score, released) in json.loads(
        (root / "picker_eci.json").read_text(encoding="utf-8")
    )["models"].items():
        scores[model_id] = score
        releases[model_id] = date.fromisoformat(released)
    return scores, releases


def _picker_highlights(grades: Mapping[str, int], now: datetime) -> list[str]:
    # Membership in the reviewed seven-day export requires real, non-probe traffic.
    # Preserve its volume order for label priority, never publish raw counts.
    demand: Counter[str] = Counter()
    for row in _fresh_evidence(now):
        demand[row["model"]] += row["ttft_samples"]
    _, releases = _picker_benchmarks()
    today = now.date()
    return sorted(
        (key for key, grade in grades.items() if grade >= 3 or demand[key]
         or today - timedelta(days=90) <= releases.get(key, date.min) <= today),
        key=lambda key: (-demand[key], -grades[key], -releases.get(key, date.min).toordinal(), key),
    )


def _latest_fusion_ids() -> set[str]:
    # Ignore rolling aliases and specialized editions (code, mini, long context).
    latest: dict[str, tuple[int, int, str]] = {}
    for key in META_MODEL_IDS:
        match = re.fullmatch(r"trustedrouter/(zeus|prometheus|liberty)-(\d+)\.(\d+)", key)
        if match and key in MODELS:
            family, major, minor = match.groups()
            version = (int(major), int(minor), key)
            latest[family] = max(latest.get(family, version), version)
    return {key for _, _, key in latest.values()}


def _fusion_task(grades: Mapping[str, int]) -> dict[str, Any]:
    # Library handbook probe, 2,000-token limit. Panel tokens are not visible
    # answer tokens: compare wall time (ms) and total billed microdollars instead.
    # Keep observations pinned to the tested version, never a rolling alias.
    samples = {
        ZEUS_3_0_MODEL_ID: ([(130_136, 151_112, True), (124_717, 160_259, True)], 0),
        PROMETHEUS_4_0_MODEL_ID: ([(99_547, 43_866, False)], 1),
        LIBERTY_4_1_MODEL_ID: ([(41_358, 45_192, True)], 0),
    }
    latest = _latest_fusion_ids()
    rows = []
    for model_id, (runs, timeouts) in samples.items():
        if model_id not in latest:
            continue
        panel_grade = max((grades.get(m.id, 0) for m in meta_candidate_models(model_id)), default=0)
        if not panel_grade:
            continue
        rows.append({
            "id": model_id,
            "panel_grade": panel_grade,
            "ms": sum(ms for ms, _, _ in runs) / len(runs),
            "cost_usd": sum(cost for _, cost, _ in runs) / (len(runs) * 1_000_000),
            "runs": len(runs),
            "limited": sum(limited for _, _, limited in runs),
            "timeouts": timeouts,
        })
    return {
        "date": "2026-12-13",
        "baseline": {"id": "anthropic/claude-fable-5.2", "ms": 14_213, "cost_usd": 0.055620},
        "models": rows,
    }


# 2026-12-13: seven single-choice library tickets per route. Median client
# milliseconds, input and output tokens. Never disclose a named route's host.
_DECISION_TASKS = {
    "trustedrouter/trev-1.0": (582, 335, 97),
    "trustedrouter/mev-1.0": (576, 279, 31),
    "trustedrouter/lev-1.0": (688, 296, 26),
    "trustedrouter/zev-1.0": (704, 274, 33),
    "trustedrouter/gev-1.0": (1085, 275, 28),
    "trustedrouter/dev-1.0": (584, 267, 32),
    "trustedrouter/oev-1.0": (1042, 322, 78),
    "trustedrouter/gemmev-1.0": (835, 291, 35),
    "typesafe-ai/jev": (360, 337, 38),
    "cloudflare/clef-2": (795, 160, 0),
    "cloudflare/clef-omni": (741, 157, 0),
    "cloudflare/clef-flash": (554, 66, 0),
    "decisionmodelsio/s1-fast-2": (547, 120, 0),
    "decisionmodelsio/s1-pro": (850, 113, 0),
    "decisionmodelsio-eu/s1-pro-5": (657, 112, 0),
}

# Selected Full scores and published ranks from multimodalart/decision-index-leaderboard
# f17a220f5c0831cea273417c3ddd5bde39e102b6 (CC BY 4.0). One marker per checkpoint.
# Decision Models' global Pro is d3, not the EU rolling profile with a fallback.
_DECISION_INDEX = {
    "decisionmodelsio-eu/s1-pro-5": ("S1 Pro 5", "Mammoth-1", 68.44, 34, "decisionmodelsio-eu"),
    "decisionmodelsio/s1-pro": ("S1 Pro", "vLLM-SR d3", 67.15, 52, "decisionmodelsio"),
    "cloudflare/clef-2": ("Clef 2", "Clef 2", 61.73, 85, "cloudflare-workers-ai"),
    "typesafe-ai/jev": ("Jev", "Jev 1.14", 60.24, 96, "typesafe"),
    "decisionmodelsio/s1-fast-2": ("S1 Fast 2", "Blink v0.3 NVFP4", 55.92, 136, "decisionmodelsio"),
    "cloudflare/clef-omni": ("Clef Omni", "Clef Omni", 45.04, 209, "cloudflare-workers-ai"),
    "cloudflare/clef-flash": ("Clef Flash", "Clef Flash", 44.43, 212, "regolo"),
}


def _picker_decisions(grades: Mapping[str, int]) -> list[dict[str, Any]]:
    dedicated = set(dedicated_decision_models())
    named = {item.model_id: item for item in decision_model_hosts() if item.live}
    rows: list[dict[str, Any]] = []
    for key, (ms, inputs, outputs) in _DECISION_TASKS.items():
        benchmark = None
        if key in _DECISION_INDEX and key in dedicated:
            label, reference, score, rank, provider = _DECISION_INDEX[key]
            # Bands are relative to other decisions, not a chat intelligence score.
            grade = 1 + sum(rank / 384 <= cutoff for cutoff in (0.5, 0.25, 0.1))
            benchmark = {"label": label, "reference": reference, "score": score, "rank": rank}
            backing = key
        elif key in named and named[key].backing_model_id != key:
            backing = named[key].backing_model_id
            provider = named[key].live[0]
            grade = grades.get(backing, 0)
        else:
            continue
        endpoint = next((e for e in endpoints_for_model(backing)
                         if e.provider == provider and e.usage_type == "Credits"), None)
        if not grade or not endpoint:
            continue
        cost = decision_sample_cost(endpoint, inputs, outputs)
        if cost:
            rows.append({
                "id": key,
                "decision_ms": ms,
                "usd_per_1k_decisions": float(cost * 1000),
                "timing_scope": "client",
                "picker_grade": grade,
                "decision_index": benchmark,
            })
    return rows


def _prepaid_task_rates(now: datetime) -> dict[tuple[str, str], float]:
    # No prompt size is known here. Take the best-sampled eligible workload
    # band for each exact route, not the fastest band or a provider-wide rate.
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for row in _fresh_evidence(now):
        if row["tps_milli"] is None:
            continue
        key = (row["model"], row["provider"])
        if key not in best or row["throughput_samples"] > best[key]["throughput_samples"]:
            best[key] = row
    return {key: row["tps_milli"] / 1000 for key, row in best.items()}


def choose_catalog_payload(
    *, test_mode: bool = False, weekly: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    catalog_models = _public_chat_models()
    now = utcnow()
    measured = measured_snapshot(test_mode=test_mode)
    payload = build_choose_catalog_payload(
        catalog_models=catalog_models,
        measured=measured,
        weekly=weekly,
        prepaid_rates=_prepaid_task_rates(now),
    )
    payload["catalog_breadth_label"] = public_catalog_claim()
    grades = _picker_grades()
    payload["picker_grades"] = {
        model["id"]: grades[model["id"]] for model in payload["models"] if model["id"] in grades
    }
    payload["picker_highlights"] = _picker_highlights(payload["picker_grades"], now)
    payload["fusion_task"] = _fusion_task(grades)
    scores, _ = _picker_benchmarks()
    payload["picker_eci"] = {key: scores[key] for key in payload["picker_grades"] if key in scores}
    # A decision has one response and a per-task price. Never advertise it
    # as a chat completion or expose an anonymous model's underlying host.
    payload["decisions"] = _picker_decisions(grades)
    return payload


def build_choose_catalog_payload(
    *,
    catalog_models: list[Model],
    measured: Mapping[str, Any],
    weekly: Mapping[str, Any] | None = None,
    prepaid_rates: Mapping[tuple[str, str], float] | None = None,
) -> dict[str, Any]:
    rates = prepaid_rates or {}
    tiers = {
        model_id: {"tier": tier_id.split("/")[1], "score": level}
        for level, tier_id in enumerate(_PICKER_TIERS, start=1)
        for model_id in TIER_MODEL_ORDERS[tier_id]
    }
    def by_route(snapshot: Mapping[str, Any]) -> dict[tuple[str, str], Mapping[str, Any]]:
        return {
            (str(row.get("model", "")), str(row.get("provider", ""))): row
            for row in snapshot.get("models", [])
            if isinstance(row, Mapping)
        }

    measured_by_route = by_route(measured)
    weekly_by_route = by_route(weekly) if weekly and weekly.get("window") == "7d" else {}
    models: list[dict[str, Any]] = []
    catalog_route_count = 0
    catalog_provider_slugs: set[str] = set()
    for model in catalog_models:
        endpoints = list(endpoints_for_model(model.id))
        catalog_route_count += len(endpoints)
        catalog_provider_slugs.update(endpoint.provider for endpoint in endpoints)
        quality = tiers.get(model.id)
        # Client test markers have an explicit, assumed position even when
        # there are no speed samples. They are not members of a routing tier.
        client_test = model.id in _CLIENT_TEST_MODELS
        requires_timing = quality is None and not client_test
        # Supplement the active catalog, never revive a model solely from
        # historical traffic or pull in its unmeasured sibling routes.
        # The monitor and public provider pin use Hixtube for the two
        # gateway-local models, not the internal dispatch name.
        offers = [(endpoint, (model.id, listing_provider(endpoint))) for endpoint in endpoints]
        if not offers or (requires_timing and not any(
            key in measured_by_route or key in weekly_by_route for _, key in offers
        )):
            continue
        endpoint_rows = [
            _endpoint_row(
                model.id,
                endpoint,
                measured_by_route.get(key),
                rates.get(key) if endpoint.usage_type == "Credits" else None,
                weekly=weekly_by_route.get(key) if endpoint.usage_type == "Credits" else None,
            )
            for endpoint, key in offers
        ]
        if requires_timing and not any(
            perf.get("p50_ttft_ms") or perf.get("estimated_ttlt_ms")
            for row in endpoint_rows if (perf := row["performance"])
        ):
            continue
        endpoint_rows.sort(
            key=lambda row: (
                -int(row["privacy_tier"]),
                int(row["prompt_price_microdollars_per_million_tokens"])
                + int(row["completion_price_microdollars_per_million_tokens"]),
                str(row["provider"]),
                str(row["usage_type"]),
            )
        )
        models.append(
            {
                "id": model.id,
                "name": SPEED_MODEL_LABELS.get(model.id, model_display_name(model)),
                **({"client_test_only": True} if client_test else {}),
                "context_length": model.context_length,
                "open_weights": model_open_weights(model),
                "quality": quality,
                "tags": _model_tags(model.id),
                "endpoints": endpoint_rows,
            }
        )

    models.sort(
        key=lambda row: (
            -int(row["quality"]["score"]) if row["quality"] else 0,
            str(row["name"]).lower(),
            str(row["id"]),
        )
    )
    return {
        "generated_at": utcnow().isoformat().replace("+00:00", "Z"),
        "performance_updated_at": str(measured.get("generated_at", "")),
        "catalog_model_count": len(catalog_models),
        "catalog_provider_count": len(catalog_provider_slugs),
        "catalog_route_count": catalog_route_count,
        "evaluated_model_count": len(models),
        "models": models,
        "routes": [_meta_route_row(route_id) for route_id in _ROUTE_IDS if route_id in MODELS],
        "privacy_tiers": [
            {"tier": tier, "label": label} for tier, label in sorted(PRIVACY_TIER_LABELS.items())
        ],
    }


def _public_chat_models() -> list[Model]:
    return sorted(
        (
            model
            for model in MODELS.values()
            if model.id not in META_MODEL_IDS
            and offers_chat(model)
            and not model.hidden_public_metadata
            and endpoints_for_model(model.id)
        ),
        key=lambda model: model.id,
    )


def _latency_metrics(measured: Mapping[str, Any]) -> dict[str, int | None]:
    timing = route_timing(measured)
    return {"p50_ttft_ms": timing.ttft_ms, "estimated_ttlt_ms": timing.estimated_ttlt_ms}


def _endpoint_row(
    model_id: str,
    endpoint: ModelEndpoint,
    measured: Mapping[str, Any] | None,
    prepaid_rate: float | None = None,
    *,
    weekly: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    slug = listing_provider(endpoint)
    provider = PROVIDERS[slug]
    tier = endpoint_privacy_tier(endpoint)
    policy_url = endpoint_provider_policy_url(endpoint)
    performance: dict[str, Any] | None = None
    if measured is not None or weekly is not None or prepaid_rate is not None:
        measured = measured or {}
        performance = {
            "sample_count": int(measured.get("sample_count") or 0),
            "uptime": measured.get("uptime"),
            **_latency_metrics(measured),
            "last_seen": measured.get("last_seen"),
        }
        # The windows overlap: never add counts or average medians. Prefer
        # today's timing for each metric; historical speed is not live uptime.
        if weekly is not None:
            older = _latency_metrics(weekly)
            start, finish = older["p50_ttft_ms"], older["estimated_ttlt_ms"]
            if performance["p50_ttft_ms"] is None and start and (
                not performance["estimated_ttlt_ms"] or start <= performance["estimated_ttlt_ms"]
            ):
                performance["p50_ttft_ms"] = start
                performance["ttft_source"] = "benchmark_7d"
            if performance["estimated_ttlt_ms"] is None and finish and (
                finish >= (performance["p50_ttft_ms"] or 1)
            ):
                performance["estimated_ttlt_ms"] = finish
                performance["ttlt_source"] = "benchmark_7d"
        # Like the probes, streamed generation speed is output / total elapsed.
        # A short first-token time alone never implies a fast completion.
        if performance["estimated_ttlt_ms"] is None and prepaid_rate and prepaid_rate > 0:
            estimate = round(1000 * TASK_OUTPUT_TOKENS / prepaid_rate)
            if estimate >= (performance["p50_ttft_ms"] or 1):
                performance["estimated_ttlt_ms"] = estimate
                performance["ttlt_source"] = "prepaid_7d"
    return {
        "provider": slug,
        "provider_name": provider.name,
        "usage_type": endpoint.usage_type,
        "privacy_tier": tier,
        "privacy_tier_label": PRIVACY_TIER_LABELS[tier],
        "stores_content": endpoint_stores_content(endpoint),
        "zero_data_retention": endpoint_zero_data_retention(endpoint),
        "confidential_compute": endpoint_confidential_compute(endpoint),
        "e2ee": endpoint_e2ee(endpoint),
        "provider_policy_url": policy_url,
        "provider_policy_rel": provider_link_rel(policy_url),
        "prompt_price_microdollars_per_million_tokens": (
            endpoint.prompt_price_microdollars_per_million_tokens
        ),
        "completion_price_microdollars_per_million_tokens": (
            endpoint.completion_price_microdollars_per_million_tokens
        ),
        "performance": performance,
    }


def _model_tags(model_id: str) -> list[str]:
    tags: list[str] = []
    lowered = model_id.lower()
    for needle, tag in (
        ("coder", "coding"),
        ("code", "coding"),
        ("vision", "vision"),
        ("-vl", "vision"),
        ("reason", "reasoning"),
        ("prover", "math"),
    ):
        if needle in lowered and tag not in tags:
            tags.insert(0, tag)
    return tags[:5]


def _meta_route_row(model_id: str) -> dict[str, Any]:
    shape = model_to_openrouter_shape(MODELS[model_id])
    trustedrouter = shape["trustedrouter"]
    assert isinstance(trustedrouter, dict)
    canonical_model_id = ROUTING_MODEL_ALIAS_TARGETS.get(model_id, model_id)
    floor = ROUTING_MODEL_MIN_PRIVACY_TIERS.get(canonical_model_id, 0)
    component_usage = model_id in ORCHESTRATION_PRIMITIVE_MODEL_IDS
    return {
        "id": model_id,
        "name": model_id.removeprefix("trustedrouter/"),
        "description": _ROUTE_DESCRIPTIONS[model_id],
        "min_privacy_tier": floor,
        "min_privacy_label": PRIVACY_TIER_LABELS[floor],
        "pricing_mode": "component_usage" if component_usage else "selected_route",
        "prompt_price_min_microdollars_per_million_tokens": (
            None
            if component_usage
            else trustedrouter["prompt_price_microdollars_per_million_tokens"]
        ),
        "prompt_price_max_microdollars_per_million_tokens": (
            None
            if component_usage
            else trustedrouter.get(
                "prompt_price_max_microdollars_per_million_tokens",
                trustedrouter["prompt_price_microdollars_per_million_tokens"],
            )
        ),
        "completion_price_min_microdollars_per_million_tokens": (
            None
            if component_usage
            else trustedrouter["completion_price_microdollars_per_million_tokens"]
        ),
        "completion_price_max_microdollars_per_million_tokens": (
            None
            if component_usage
            else trustedrouter.get(
                "completion_price_max_microdollars_per_million_tokens",
                trustedrouter["completion_price_microdollars_per_million_tokens"],
            )
        ),
        "candidate_count": len(trustedrouter.get("auto_candidates") or []),
    }
