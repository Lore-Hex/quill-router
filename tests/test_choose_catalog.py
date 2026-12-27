from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from trusted_router import choose_catalog, model_ranking
from trusted_router.catalog import (
    ADVISOR_MODEL_ID,
    AUTO_MODEL_ID,
    CHEAP_MODEL_ID,
    CONFIDENTIAL_MODEL_ID,
    E2E_MODEL_ID,
    EU_MODEL_ID,
    FAST_MODEL_ID,
    MODELS,
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_ZERO_RETENTION,
    PROFESSIONAL_MODEL_ID,
    ROUTING_MODEL_MIN_PRIVACY_TIERS,
    SYNTH_MODEL_ID,
    TIER_MODEL_ORDERS,
    VERIFIED_MODEL_ID,
    ZDR_MODEL_ID,
    endpoint_privacy_tier,
)
from trusted_router.choose_catalog import build_choose_catalog_payload
from trusted_router.config import Settings
from trusted_router.routing import chat_route_endpoint_candidates


def _walk(value: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(value, Mapping):
        for key, child in value.items():
            yield str(key), child
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def test_choose_catalog_is_compact_endpoint_scoped_and_cached(client: TestClient) -> None:
    response = client.get("/choose/catalog.json")

    assert response.status_code == 200
    assert response.headers["x-tr-cache"] == "bypass"
    assert response.headers["cache-control"] == (
        "public, max-age=15, s-maxage=300, stale-while-revalidate=86400"
    )

    payload = response.json()
    # Compact per route, about 513 bytes in December 2026: a limit on the whole
    # file fails for each provider we add, not for a route that grew.
    routes = sum(len(model["endpoints"]) for model in payload["models"])
    assert len(response.content) < 560 * routes
    from trusted_router.homepage import public_catalog_claim

    assert payload["catalog_breadth_label"] == public_catalog_claim()
    assert payload["catalog_model_count"] > payload["evaluated_model_count"] > 0
    assert payload["catalog_provider_count"] > 0
    assert payload["catalog_route_count"] > payload["catalog_model_count"]
    for model in payload["models"]:
        quality = model["quality"]
        if model.get("client_test_only"):
            assert model["id"] in {"hixtube/peanut", "hixtube/walnut"}
            assert quality is None
        elif quality is None:
            assert any(
                data.get("p50_ttft_ms") or data.get("estimated_ttlt_ms")
                for e in model["endpoints"] if (data := e["performance"])
            )
        else:
            assert set(quality) == {"score", "tier"}
            assert 1 <= quality["score"] <= 4
            assert model["id"] in TIER_MODEL_ORDERS["trustedrouter/" + quality["tier"]]
        assert model["endpoints"]
        for endpoint in model["endpoints"]:
            assert isinstance(endpoint["prompt_price_microdollars_per_million_tokens"], int)
            assert isinstance(endpoint["completion_price_microdollars_per_million_tokens"], int)
            assert endpoint["provider"]
            assert endpoint["usage_type"] in {"BYOK", "Credits"}
            assert endpoint["privacy_tier"] in {0, 1, 2, 3, 4}
            if endpoint["privacy_tier"] == PRIVACY_TIER_CONFIDENTIAL:
                assert endpoint["zero_data_retention"] is True
                assert endpoint["confidential_compute"] is True
                assert endpoint["e2ee"] is True
            if endpoint["performance"] is not None:
                assert "p50_tokens_per_second" not in endpoint["performance"]

    forbidden_keys = {
        "api_key",
        "authorization",
        "byok_key",
        "prompt",
        "output",
        "secret",
        "workspace_id",
    }
    assert not ({key.lower() for key, _value in _walk(payload)} & forbidden_keys)


def test_picker_fusion_tasks_only_cover_latest_releases(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = client.get("/choose/catalog.json").json()
    task = data["fusion_task"]
    records = {row["id"]: row for row in task["models"]}
    assert len(records) == len(task["models"]) == 3
    assert records.keys().isdisjoint(model["id"] for model in data["models"])
    assert task["baseline"]["id"] == "anthropic/claude-fable-5.2"
    assert records.keys() == choose_catalog._latest_fusion_ids()
    for record in records.values():
        assert record["ms"] > 0 and record["cost_usd"] > 0
        assert record["panel_grade"] in (1, 2, 3, 4)
        assert 0 <= record["limited"] <= record["runs"]
    assert records["trustedrouter/zeus-3.0"]["limited"] == 2
    assert records["trustedrouter/prometheus-4.0"]["timeouts"] == 1
    assert choose_catalog._fusion_task({})["models"] == []
    # A new release must not inherit a measurement from its predecessor.
    newer = "trustedrouter/liberty-4.10"
    monkeypatch.setattr(choose_catalog, "META_MODEL_IDS", {*choose_catalog.META_MODEL_IDS, newer})
    monkeypatch.setitem(MODELS, newer, MODELS["trustedrouter/liberty-4.1"])
    updated = choose_catalog._fusion_task(choose_catalog._picker_grades())
    assert {row["id"] for row in updated["models"]} == records.keys() - {"trustedrouter/liberty-4.1"}


def test_picker_decisions_match_live_routes_without_exposing_hosts(client: TestClient) -> None:
    from trusted_router.decision_model_page import decision_model_hosts, decision_sample_cost

    data = client.get("/choose/catalog.json").json()
    records = {r["id"]: r for r in data["decisions"]}
    assert len(records) == len(data["decisions"])
    assert records.keys().isdisjoint(m["id"] for m in data["models"])
    documented = {item.model_id: item for item in decision_model_hosts() if item.live}
    assert documented.keys() <= records.keys()
    assert {k for k, row in records.items() if row["decision_index"]} == {
        "typesafe-ai/jev", "cloudflare/clef-2", "cloudflare/clef-omni", "cloudflare/clef-flash",
        "decisionmodelsio/s1-pro", "decisionmodelsio-eu/s1-pro-5", "decisionmodelsio/s1-fast-2",
    }
    for key, row in records.items():
        ms, inputs, outputs = choose_catalog._DECISION_TASKS[key]
        if row["decision_index"]:
            label, reference, score, rank, host = choose_catalog._DECISION_INDEX[key]
            benchmark = {"label": label, "reference": reference, "score": score, "rank": rank}
            assert key in choose_catalog.dedicated_decision_models()
            backing = key
            grade = 4 if rank <= 38 else 3 if rank <= 96 else 2 if rank <= 192 else 1
        else:
            benchmark = None
            backing = documented[key].backing_model_id
            host = documented[key].live[0]
            grade = choose_catalog._picker_grades()[backing]
        endpoint = next(e for e in choose_catalog.endpoints_for_model(backing)
                        if e.provider == host and e.usage_type == "Credits")
        cost = decision_sample_cost(endpoint, inputs, outputs)
        assert cost and ms > 0
        assert row == {
            "id": key,
            "decision_ms": ms,
            "usd_per_1k_decisions": float(cost * 1000),
            "timing_scope": "client",
            "picker_grade": grade,
            "decision_index": benchmark,
        }
    assert records["cloudflare/clef-2"]["decision_index"]["score"] == 61.73
    assert records["typesafe-ai/jev"]["decision_index"]["reference"] == "Jev 1.14"
    assert records["decisionmodelsio-eu/s1-pro-5"]["decision_index"]["rank"] == 34


def test_picker_decisions_never_reuse_a_retired_or_ungraded_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(choose_catalog, "dedicated_decision_models", lambda: ["cloudflare/clef-2"])
    rows = choose_catalog._picker_decisions({})
    assert [row["id"] for row in rows] == ["cloudflare/clef-2"]
    monkeypatch.setattr(choose_catalog, "endpoints_for_model", lambda _: [])
    assert choose_catalog._picker_decisions(choose_catalog._picker_grades()) == []


def test_picker_grades_follow_the_index_without_rewriting_route_membership(client: TestClient) -> None:
    from pathlib import Path

    doc = json.loads((Path(choose_catalog.__file__).parent / "data/grade_members.json").read_text())
    levels = {
        model_id: level
        for level, grade in enumerate(("efficient", "professional", "advanced", "frontier"), start=1)
        for model_id in doc["grades"][grade]
    }
    assert len(levels) == sum(map(len, doc["grades"].values()))
    grades = choose_catalog._picker_grades()
    assert levels.items() <= grades.items()
    assert "openai/gpt-oss-20b-finetune" not in grades
    assert "unlisted/anything" not in grades
    data = client.get("/choose/catalog.json").json()
    assert data["picker_grades"] == {
        model["id"]: grades[model["id"]] for model in data["models"] if model["id"] in grades
    }
    for model in data["models"]:
        if not any(model["id"] in group for group in TIER_MODEL_ORDERS.values()):
            assert model["quality"] is None


def test_picker_variants_follow_base_grade_only() -> None:
    grades = choose_catalog._picker_grades()
    grouped = choose_catalog._PICKER_GRADE_VARIANTS
    assert grades["deepseek/deepseek-v4.1-flash-1017"] == grades["deepseek/deepseek-v4-1-flash"]
    assert grades["deepseek/deepseek-v4-1-flash-uncensored"] == grades["deepseek/deepseek-v4.1-flash-1017"]
    assert grades["lyber/ergo-abliterated"] == grades["amazon/ergo"]
    seen: set[str] = set()
    for base, variants in grouped.items():
        for variant in variants:
            assert variant not in seen and variant not in grouped
            seen.add(variant)
            assert grades.get(variant) == grades.get(base)
    # No substring matching or guesses for an unknown underlying checkpoint.
    assert "deepseek/deepseek-v4-1-flash-unrelated" not in grades
    assert "abliteration/abliterated-model" not in grades


def test_picker_speed_variants_do_not_borrow_measurements(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214

    grades = choose_catalog._picker_grades()
    for suffix in ("fast", "ultrafast", "ultra", "ultra-chat", "us"):
        assert grades[f"{DEEPSEEK_FLASH_1214}-{suffix}"] == grades[DEEPSEEK_FLASH_1214]
    assert f"{DEEPSEEK_FLASH_1214}-experimental" not in grades
    model = MODELS[f"{DEEPSEEK_FLASH_1214}-ultra"]
    drop_routes(monkeypatch, model.id)
    serve_on_fixture_route(monkeypatch, model.id, "lithosai", author="deepseek")
    sample = {"provider": "lithosai", "ttft_sample_count": 2, "p50_ttft_ms": 123}
    assert not build_choose_catalog_payload(
        catalog_models=[model], measured={"models": [dict(sample, model=DEEPSEEK_FLASH_1214)]},
    )["models"]
    row, = build_choose_catalog_payload(
        catalog_models=[model], measured={"models": [dict(sample, model=model.id)]},
    )["models"]
    assert row["name"] == "DeepSeek V4.1 Flash 1214 Ultra"
    assert row["endpoints"][0]["performance"]["p50_ttft_ms"] == 123


def test_picker_client_tests_use_exact_public_monitor_identity() -> None:
    from trusted_router.provider_contracts import PEANUT_ID, WALNUT_ID

    untimed = build_choose_catalog_payload(
        catalog_models=[MODELS[PEANUT_ID], MODELS[WALNUT_ID]], measured={"models": []},
    )
    assert {m["id"] for m in untimed["models"]} == {PEANUT_ID, WALNUT_ID}
    for model in untimed["models"]:
        assert model["client_test_only"] and model["endpoints"][0]["performance"] is None
    sample = {"provider": "hixtube", "ttft_sample_count": 3}
    payload = build_choose_catalog_payload(
        catalog_models=[MODELS[PEANUT_ID], MODELS[WALNUT_ID]],
        measured={"models": [dict(sample, model=PEANUT_ID, p50_ttft_ms=140)]},
        weekly={"window": "7d", "models": [dict(sample, model=WALNUT_ID, p50_ttft_ms=180)]},
    )
    models = {m["id"]: m for m in payload["models"]}
    for key, expected in ((PEANUT_ID, 140), (WALNUT_ID, 180)):
        assert choose_catalog._picker_grades()[key] == 1
        assert models[key]["quality"] is None and models[key]["client_test_only"] is True
        endpoint, = models[key]["endpoints"]
        assert endpoint["provider"] == "hixtube"
        assert endpoint["performance"]["p50_ttft_ms"] == expected
        assert endpoint["performance"]["estimated_ttlt_ms"] is None
    assert models[WALNUT_ID]["endpoints"][0]["performance"]["ttft_source"] == "benchmark_7d"


def test_picker_links_current_comparisons_and_sample_report(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import dashboard
    from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214

    link = f"/models/{DEEPSEEK_FLASH_1214}/performance"
    monkeypatch.setattr(dashboard, "_performance_hrefs", lambda settings: {DEEPSEEK_FLASH_1214: link})
    page = client.get("/choose").text
    assert f'href="{link}"' in page
    assert "/models/moonshotai/kimi-k3.1-pro/performance" not in page
    for path in ("/leaderboard", "/leaderboard?window=7d", "/leaderboard/ultrafast", "/leaderboard/video"):
        assert f'href="{path}"' in page
    prompt = page.split('<textarea id="picker-prompt"', 1)[1].split("</textarea>", 1)[0]
    assert "DeepSeek V4.1 Flash 1214" in prompt
    assert "peanut" not in prompt.lower() and "walnut" not in prompt.lower()
    assert "Make a PDF report I can share with my boss and coworkers" in prompt.split("\n\n")[-1]
    sample = "/static/NYTE-TrustedRouter-Model-Review.pdf"
    assert f'href="{sample}"' in page
    response = client.get(sample)
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    assert response.content.startswith(b"%PDF-")


def test_choose_catalog_never_inherits_privacy_from_another_provider(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # DeepSeek V4 Pro on a standard gmi route and a zero-retention route, as
    # fixtures: which hosts serve it today is provider state.
    model_id = "deepseek/deepseek-v4-pro"
    monkeypatch.setitem(TIER_MODEL_ORDERS, PROFESSIONAL_MODEL_ID, (model_id,))
    drop_routes(monkeypatch, model_id)
    standard = serve_on_fixture_route(monkeypatch, model_id, "gmi", author="deepseek")
    zdr = serve_on_fixture_route(monkeypatch, model_id, "together", author="deepseek")
    assert (endpoint_privacy_tier(standard), endpoint_privacy_tier(zdr)) == (0, 2), "fixture"
    payload = client.get("/choose/catalog.json").json()
    gmi_endpoints = [
        endpoint
        for model in payload["models"]
        for endpoint in model["endpoints"]
        if endpoint["provider"] == "gmi"
    ]

    assert gmi_endpoints
    assert {endpoint["privacy_tier"] for endpoint in gmi_endpoints} == {0}
    assert all(endpoint["privacy_tier_label"] == "Open" for endpoint in gmi_endpoints)

    deepseek = next(
        model for model in payload["models"] if model["id"] == "deepseek/deepseek-v4-pro"
    )
    assert any(endpoint["privacy_tier"] == 2 for endpoint in deepseek["endpoints"])
    assert all(endpoint["privacy_tier"] < 3 for endpoint in deepseek["endpoints"])


def test_choose_route_guarantees_match_runtime_source_of_truth(
    client: TestClient,
    test_settings: Settings,
) -> None:
    routes = {route["id"]: route for route in client.get("/choose/catalog.json").json()["routes"]}

    assert routes[AUTO_MODEL_ID]["min_privacy_tier"] == 0
    assert routes[FAST_MODEL_ID]["min_privacy_tier"] == 0
    assert routes[CHEAP_MODEL_ID]["min_privacy_tier"] == 0
    assert routes[EU_MODEL_ID]["min_privacy_tier"] == 0
    assert routes[ZDR_MODEL_ID]["min_privacy_tier"] == PRIVACY_TIER_ZERO_RETENTION
    assert routes[E2E_MODEL_ID]["min_privacy_tier"] == PRIVACY_TIER_CONFIDENTIAL
    assert routes[CONFIDENTIAL_MODEL_ID]["min_privacy_tier"] == PRIVACY_TIER_CONFIDENTIAL
    assert routes[VERIFIED_MODEL_ID]["min_privacy_tier"] == PRIVACY_TIER_CONFIDENTIAL
    assert ROUTING_MODEL_MIN_PRIVACY_TIERS[ZDR_MODEL_ID] == PRIVACY_TIER_ZERO_RETENTION
    assert ROUTING_MODEL_MIN_PRIVACY_TIERS[E2E_MODEL_ID] == PRIVACY_TIER_CONFIDENTIAL
    assert AUTO_MODEL_ID not in ROUTING_MODEL_MIN_PRIVACY_TIERS
    assert CHEAP_MODEL_ID not in ROUTING_MODEL_MIN_PRIVACY_TIERS

    zdr_candidates = chat_route_endpoint_candidates({"model": ZDR_MODEL_ID}, test_settings)
    e2e_candidates = chat_route_endpoint_candidates({"model": E2E_MODEL_ID}, test_settings)
    assert zdr_candidates
    assert e2e_candidates
    assert all(
        endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_ZERO_RETENTION
        for _model, endpoint in zdr_candidates
    )
    assert all(
        endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_CONFIDENTIAL
        for _model, endpoint in e2e_candidates
    )
    assert all(endpoint.provider != "gmi" for _model, endpoint in e2e_candidates)


def test_choose_orchestration_pricing_is_component_usage_not_free(client: TestClient) -> None:
    routes = {route["id"]: route for route in client.get("/choose/catalog.json").json()["routes"]}
    synth = routes[SYNTH_MODEL_ID]

    assert synth["pricing_mode"] == "component_usage"
    assert synth["prompt_price_min_microdollars_per_million_tokens"] is None
    assert synth["completion_price_min_microdollars_per_million_tokens"] is None
    assert "Every inner inference call is billable" in synth["description"]

    advisor = routes[ADVISOR_MODEL_ID]
    assert advisor["pricing_mode"] == "component_usage"
    assert advisor["prompt_price_min_microdollars_per_million_tokens"] is None
    assert advisor["completion_price_min_microdollars_per_million_tokens"] is None
    assert "Every inner inference call is billable" in advisor["description"]


def test_choose_catalog_omits_unmeasured_models_outside_tiers(monkeypatch: pytest.MonkeyPatch) -> None:
    model = MODELS["openai/gpt-5.5"]
    for key in TIER_MODEL_ORDERS:
        monkeypatch.setitem(TIER_MODEL_ORDERS, key, ())
    payload = build_choose_catalog_payload(
        catalog_models=[model],
        measured={"models": [], "generated_at": "2026-07-18T00:00:00Z"},
    )

    assert payload["catalog_model_count"] == 1
    assert payload["catalog_route_count"] > 0
    assert payload["evaluated_model_count"] == 0
    assert payload["models"] == []


def test_choose_catalog_uses_first_party_task_time_per_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = MODELS["openai/gpt-5.5"]
    monkeypatch.setitem(TIER_MODEL_ORDERS, PROFESSIONAL_MODEL_ID, (model.id,))
    drop_routes(monkeypatch, model.id)
    for provider in ("gmi", "together"):
        serve_on_fixture_route(monkeypatch, model.id, provider, author="openai")
    measured = {
        "model": model.id,
        "provider": "gmi",
        "p50_ttft_ms": 250,
        "ttft_sample_count": 4,
        "p50_tokens_per_second": 100,
        "throughput_sample_count": 2,
    }
    payload = build_choose_catalog_payload(catalog_models=[model], measured={"models": [measured]})
    row = payload["models"][0]
    assert row["quality"] == {"tier": "professional", "score": 2}
    metrics = {e["provider"]: e["performance"] for e in row["endpoints"]}
    assert metrics["gmi"]["p50_ttft_ms"] == 250
    # Effective tokens/sec already includes startup. Don't add TTFT a second time.
    assert metrics["gmi"]["estimated_ttlt_ms"] == 10_000
    assert metrics["together"] is None

    for key in TIER_MODEL_ORDERS:
        monkeypatch.setitem(TIER_MODEL_ORDERS, key, ())
    unranked = build_choose_catalog_payload(catalog_models=[model], measured={"models": [measured]})
    assert unranked["models"][0]["quality"] is None
    assert unranked["models"][0]["endpoints"] == row["endpoints"]


def test_weekly_timings_fill_only_missing_exact_credit_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    model = MODELS["openai/gpt-5.5"]
    for key in TIER_MODEL_ORDERS:
        monkeypatch.setitem(TIER_MODEL_ORDERS, key, ())
    drop_routes(monkeypatch, model.id)
    for provider in ("gmi", "together", "openai"):
        serve_on_fixture_route(monkeypatch, model.id, provider, author="openai")
    serve_on_fixture_route(monkeypatch, model.id, "gmi", author="openai", usage_type="BYOK")
    base = {
        "model": model.id, "provider": "gmi", "sample_count": 10, "uptime": 0.9,
        "p50_tokens_per_second": 50, "throughput_sample_count": 3,
        "p50_ttft_ms": 150, "ttft_sample_count": 5,
    }
    weekly = {"window": "7d", "models": [
        base, dict(base, provider="together"), dict(base, provider="openai", model="other"),
    ]}
    payload = build_choose_catalog_payload(
        catalog_models=[model], measured={"models": [
            dict(base, provider="together", p50_ttft_ms=80, throughput_sample_count=1,
                 p50_tokens_per_second=500, uptime=1),
        ]}, weekly=weekly,
        prepaid_rates={(model.id, "together"): 200},
    )
    endpoints = payload["models"][0]["endpoints"]
    metrics = {(e["provider"], e["usage_type"]): e["performance"] for e in endpoints}
    assert metrics["gmi", "BYOK"] is None
    assert metrics["openai", "Credits"] is None
    old = metrics["gmi", "Credits"]
    assert old["uptime"] is None and old["last_seen"] is None and old["sample_count"] == 0
    assert old["p50_ttft_ms"] == 150 and old["estimated_ttlt_ms"] == 20_000
    assert old["ttft_source"] == old["ttlt_source"] == "benchmark_7d"
    mixed = metrics["together", "Credits"]
    assert mixed["p50_ttft_ms"] == 80 and "ttft_source" not in mixed
    assert mixed["estimated_ttlt_ms"] == 20_000 and mixed["uptime"] == 1
    assert mixed["ttlt_source"] == "benchmark_7d"

    def metrics_for(today: dict[str, Any], week: dict[str, Any]) -> dict[str, Any]:
        result = build_choose_catalog_payload(
            catalog_models=[model], measured={"models": [today]},
            weekly={"window": "7d", "models": [week]},
        )
        return next(e["performance"] for e in result["models"][0]["endpoints"]
                    if e["provider"] == "gmi" and e["usage_type"] == "Credits")

    fresh = metrics_for(dict(base, ttft_sample_count=1, p50_tokens_per_second=100), base)
    assert fresh["estimated_ttlt_ms"] == 10_000 and "ttlt_source" not in fresh
    assert fresh["ttft_source"] == "benchmark_7d"
    assert metrics_for(dict(base, p50_ttft_ms=25_000), base)["estimated_ttlt_ms"] is None
    thin = dict(base, throughput_sample_count=1, ttft_sample_count=1)
    assert not build_choose_catalog_payload(
        catalog_models=[model], measured={"models": [thin]},
        weekly={"window": "7d", "models": [thin]},
    )["models"]


def test_public_picker_epoch_matches_do_not_invent_variant_scores() -> None:
    scores, releases = choose_catalog._picker_benchmarks()
    assert scores["anthropic/claude-fable-5.2"] > scores["amazon/ergo"]
    assert releases["deepseek/deepseek-v4.1-flash-1017"].isoformat() == "2026-10-17"
    assert "lyber/ergo-abliterated" not in scores
    assert "deepseek/deepseek-v4-1-flash-uncensored" not in scores


def test_picker_shortlist_uses_recent_ranked_or_fresh_popular_models(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 13, tzinfo=UTC)
    grades = {"new": 1, "old": 1, "used": 2, "high": 3, "best": 4, "future": 2}
    dates = {"new": now.date() - timedelta(days=90), "old": now.date() - timedelta(days=91),
             "future": now.date() + model_ranking.MAX_AGE + timedelta(days=1)}
    monkeypatch.setattr(choose_catalog, "_picker_benchmarks", lambda: ({}, dates))
    monkeypatch.setattr(choose_catalog, "_load_route_evidence", lambda: (
        now, [{"model": "used", "ttft_samples": 123}, {"model": "other", "ttft_samples": 234}],
    ))
    assert choose_catalog._picker_highlights(grades, now) == ["used", "best", "high", "new"]
    assert choose_catalog._picker_highlights(grades, now + model_ranking.MAX_AGE) == ["best", "high"]


def test_task_time_requires_fresh_workload_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 11, tzinfo=UTC)
    route = {"model": "a/b", "provider": "host", "ttft_samples": 100, "ttft_ms": 100}
    evidence = model_ranking.validate_evidence({
        "version": 1, "window": "7d", "generated_at": now.isoformat(),
        "routes": [
            dict(route, input_bucket=0, throughput_samples=70, tps_milli=50_000),
            dict(route, input_bucket=1, throughput_samples=30, tps_milli=200_000),
            dict(route, input_bucket=2, throughput_samples=0, tps_milli=None),
        ],
    })
    monkeypatch.setattr(choose_catalog, "_load_route_evidence", lambda: evidence)
    assert choose_catalog._prepaid_task_rates(now) == {("a/b", "host"): 50.0}
    assert not choose_catalog._prepaid_task_rates(now - timedelta(seconds=1))
    assert not choose_catalog._prepaid_task_rates(now + model_ranking.MAX_AGE)


def test_task_time_fallback_is_exact_prepaid_only_and_preserves_benchmarks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = MODELS["openai/gpt-5.5"]
    monkeypatch.setitem(TIER_MODEL_ORDERS, PROFESSIONAL_MODEL_ID, (model.id,))
    drop_routes(monkeypatch, model.id)
    for provider in ("gmi", "together", "openai"):
        serve_on_fixture_route(monkeypatch, model.id, provider, author="openai")
    serve_on_fixture_route(monkeypatch, model.id, "gmi", author="openai", usage_type="BYOK")
    payload = build_choose_catalog_payload(
        catalog_models=[model],
        measured={"models": [{
            "model": model.id, "provider": "together",
            "p50_tokens_per_second": 100, "throughput_sample_count": 3,
        }]},
        prepaid_rates={(model.id, "gmi"): 50, (model.id, "together"): 200, ("other", "openai"): 500},
    )
    metrics = {(e["provider"], e["usage_type"]): e["performance"]
               for e in payload["models"][0]["endpoints"]}
    assert metrics[("gmi", "Credits")]["estimated_ttlt_ms"] == 20_000
    assert metrics[("gmi", "Credits")]["ttlt_source"] == "prepaid_7d"
    assert metrics[("together", "Credits")]["estimated_ttlt_ms"] == 10_000
    assert metrics[("gmi", "BYOK")] is None
    assert metrics[("openai", "Credits")] is None


@pytest.mark.parametrize("speed,count", [(0, 3), (None, 5), (-1, 4), (120, 1), (float("nan"), 3)])
def test_missing_or_thin_speed_measurements_are_not_estimates(speed: float | None, count: int) -> None:
    from trusted_router.choose_catalog import _latency_metrics

    metrics = _latency_metrics({"p50_tokens_per_second": speed, "throughput_sample_count": count})
    assert metrics == {"p50_ttft_ms": None, "estimated_ttlt_ms": None}


def test_choose_page_and_client_do_not_repeat_old_false_claims(client: TestClient) -> None:
    page = client.get("/choose").text
    script = client.get("/static/choose-app.js").text
    combined = f"{page}\n{script}".lower()

    assert "best fit, zero-retention" not in combined
    assert "cheapest capable, tee" not in combined
    assert "every model trustedrouter can reach plotted" not in combined
    assert "tps≈" not in combined
    assert "measured throughput" not in combined
    assert "p50_tokens_per_second" not in script
    assert "aiiq.org" not in combined
    assert "ai iq" not in combined
    assert "p50_ttft_ms" in script
    assert "estimated_ttlt_ms" in script
    assert "time to last token" in page
    assert 'const catalog_url = "/choose/catalog.json"' in combined
    assert "/v1/models" not in script
    assert "/ai-iq/models.json" not in script
    assert json.dumps(client.get("/choose/catalog.json").json()) not in page
