"""OpenAI's Ultrafast tier, sold as models of its own.

https://developers.openai.com/api/docs/guides/ultrafast-mode (read 2026-12-29).
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from scripts.pricing import base
from scripts.pricing.providers import openai
from tests.pinned_manifests import serve_manifest_rows
from tests.test_async_settle_handler import env as env
from trusted_router.catalog import endpoint_for_id
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.money import token_cost_microdollars
from trusted_router.provider_contracts import (
    OPENAI_ULTRAFAST_BASE_MODELS,
    provider_model_available_from_gateway_region,
)
from trusted_router.synthetic import fast_routes, long_rounds
from trusted_router.synthetic import long_output as bench

ULTRA = "openai/gpt-6.2-astra-ultrafast"
OLDER = "openai/gpt-6-astra-ultrafast"
STANDARD = "openai/gpt-6.2-astra"

# From https://developers.openai.com/api/docs/pricing.md on 2026-12-29.
HEADER = (
    "| Model | Short context input | Short context output | Short context cached input "
    "| Short context 30m write | Short context 12h write | Long context input | Long context output "
    "| Long context cached input | Long context 30m write | Long context 12h write |\n"
    + "| --- " * 11 + "|\n"
)
FAST_ROW = "| gpt-6.2-astra | $16.00 | $80.00 | $0.80 | $20.00 | $40.00 | $32.00 | $120.00 | $1.60 | $40.00 | $80.00 |\n"
NEW_ROW = "| gpt-6.2-astra | $24.00 | $120.00 | $1.20 | $30.00 | $60.00 | $48.00 | $180.00 | $2.40 | $60.00 | $120.00 |\n"
OLD_ROW = "| gpt-6-astra | $60.00 | $300.00 | $6.00 | $75.00 | $150.00 | $120.00 | $450.00 | $12.00 | $150.00 | $300.00 |\n"
STANDARD_ROWS = (
    "| gpt-6.2-astra | $8.00 | $40.00 | $0.40 | $10.00 | $20.00 | $16.00 | $60.00 | $0.80 | $20.00 | $40.00 |\n"
    "| gpt-6-astra | $10.00 | $50.00 | $1.00 | $12.50 | $25.00 | $20.00 | $75.00 | $2.00 | $25.00 | $50.00 |\n"
)
ULTRAFAST = "Ultrafast\n\n### Ultrafast pricing data\n\n" + HEADER + NEW_ROW + OLD_ROW
PAGE = (
    "Standard\n\n### Standard pricing data\n\n" + HEADER + STANDARD_ROWS
    + "\nFast\n\n### Fast pricing data\n\n" + HEADER + FAST_ROW + "\n" + ULTRAFAST
)


def _rates(price: base.ModelPrice) -> list[tuple[int | None, int, int, int | None]]:
    return [(t.max_prompt_tokens, t.prompt_micro_per_m, t.completion_micro_per_m, t.prompt_cached_micro_per_m)
            for t in price.tiers]


def test_the_price_is_the_ultrafast_table_and_no_other() -> None:
    prices = openai._ultrafast_prices(PAGE)
    assert _rates(prices[ULTRA]) == [(272_000, 24_000_000, 120_000_000, 1_200_000), (None, 48_000_000, 180_000_000, 2_400_000)]
    assert _rates(prices[OLDER]) == [(272_000, 60_000_000, 300_000_000, 6_000_000), (None, 120_000_000, 450_000_000, 12_000_000)]
    assert set(prices) == {ULTRA, OLDER} == set(OPENAI_ULTRAFAST_BASE_MODELS)


@pytest.mark.parametrize("page", [
    PAGE.replace("### Ultrafast pricing data", "### Rapid pricing data"),
    PAGE + "\n" + ULTRAFAST,
    PAGE.replace(NEW_ROW, NEW_ROW + NEW_ROW),
    PAGE.replace(NEW_ROW, ""),
    PAGE.replace(NEW_ROW, NEW_ROW.replace("$120.00", "-", 1)),
    PAGE.replace(NEW_ROW, NEW_ROW.replace("$24.00", "$0.00")),
    PAGE.replace(NEW_ROW, NEW_ROW.replace("$120.00", "$99999", 1)),
    PAGE.replace(NEW_ROW, NEW_ROW.replace("$2.40", "$99999")),
    PAGE.replace(NEW_ROW, NEW_ROW.replace("$30.00", "-")),
    PAGE.replace(NEW_ROW, NEW_ROW.replace("$30.00", "$36.00")),
    PAGE.replace(NEW_ROW, NEW_ROW.replace("| $24.00 ", "")),
    PAGE.replace("Short context output", "Short context something"),
    PAGE.replace("Short context 30m write", "Short context input"),
])
def test_a_table_that_is_not_clear_gives_no_price(page: str) -> None:
    assert page != PAGE
    assert ULTRA not in openai._ultrafast_prices(page)


def test_columns_are_read_by_name_not_place() -> None:
    def swap(line: str) -> str:
        cells = line.strip().strip("|").split("|")
        cells[1], cells[2] = cells[2], cells[1]
        return "|" + "|".join(cells) + "|\n"

    table = HEADER.splitlines(keepends=True) + [NEW_ROW]
    moved = "### Ultrafast pricing data\n" + "".join(swap(line) for line in table)
    assert _rates(openai._ultrafast_prices(moved)[ULTRA]) == _rates(openai._ultrafast_prices(PAGE)[ULTRA])


def _refresh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, page: str = PAGE, listed: tuple[str, ...] = (
    "gpt-6.2-astra", "gpt-6-astra",
), works: bool = True) -> tuple[list[str], dict[str, dict[str, Any]], base.ProviderPricingResult]:
    manifest = tmp_path / "openai.json"
    monkeypatch.setattr(openai, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(openai, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(openai, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(base, "fetch_html", lambda *_args, **_kwargs: page)
    monkeypatch.setattr(base, "_RUNTIME_REQUIRED_MODELS", {"openai": frozenset()})
    monkeypatch.setattr(openai, "EXPECTED_MODELS", ["openai/gpt-6-astra"])
    monkeypatch.setattr(openai, "fetch_json", lambda *_a, **_k: {"data": [{"id": m} for m in listed]})
    monkeypatch.setattr(openai, "probe_openai_chat", lambda **_kwargs: True)
    calls: list[str] = []

    def ultrafast(*, api_key: str, model: str) -> bool:
        calls.append(model)
        return works

    monkeypatch.setattr(openai, "probe_openai_ultrafast", ultrafast)
    result = openai.fetch()
    openai.write_provider_manifest(result)
    return calls, {row["id"]: row for row in json.loads(manifest.read_text())["models"]}, result


def test_a_refresh_lists_both_after_a_call_at_the_tier(monkeypatch, tmp_path) -> None:
    calls, rows, _ = _refresh(monkeypatch, tmp_path)
    assert calls == ["gpt-6-astra", "gpt-6.2-astra"]
    for model_id, native in ((ULTRA, "gpt-6.2-astra-ultrafast"), (OLDER, "gpt-6-astra-ultrafast")):
        assert rows[model_id]["routable"] is True
        assert rows[model_id]["upstream_id"] == native
        assert rows[model_id]["context_length"] == 1_050_000
    assert rows[ULTRA]["output_token_price_per_m"] == 120_000_000
    assert rows[STANDARD]["output_token_price_per_m"] == 40_000_000
    assert rows[STANDARD]["upstream_id"] == "gpt-6.2-astra"


def test_a_failed_call_a_missing_price_or_a_missing_model_is_not_sold(monkeypatch, tmp_path) -> None:
    (tmp_path / "a").mkdir()
    _, rows, _ = _refresh(monkeypatch, tmp_path / "a", works=False)
    assert rows[ULTRA]["routable"] is False and rows[STANDARD]["routable"] is True
    (tmp_path / "b").mkdir()
    calls, rows, result = _refresh(monkeypatch, tmp_path / "b", page=PAGE.replace(NEW_ROW, ""))
    assert ULTRA not in rows and rows[OLDER]["routable"] is True and calls == ["gpt-6-astra"]
    assert any("no single Ultrafast price for openai/gpt-6.2-astra" in note for note in result.notes)
    (tmp_path / "c").mkdir()
    calls, rows, _ = _refresh(monkeypatch, tmp_path / "c", listed=("gpt-6-astra",))
    assert ULTRA not in rows and calls == ["gpt-6-astra"]


ANSWER = {"status": "completed", "service_tier": "ultrafast", "model": "gpt-6.2-astra", "output": [
    {"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": "PONG"}]}],
           "usage": {"input_tokens": 9, "output_tokens": 5}}


@pytest.mark.parametrize(("answer", "works"), [
    (ANSWER, True),
    (ANSWER | {"model": "gpt-6.2-astra-2026-11-02"}, True),
    (ANSWER | {"model": "gpt-6.2-sol"}, False),
    (ANSWER | {"service_tier": "default"}, False),
    (ANSWER | {"status": "incomplete"}, False),
    (ANSWER | {"output": []}, False),
    (ANSWER | {"output": [{"type": "message", "content": []}]}, False),
    (ANSWER | {"output": [{"type": "message", "content": [{"type": "output_text", "text": " "}]}]}, False),
    (ANSWER | {"output": [{"type": "message", "content": [{"type": "refusal", "refusal": "No."}]}]}, False),
    (ANSWER | {"usage": None}, False),
    (ANSWER | {"usage": {"input_tokens": 9, "output_tokens": 0}}, False),
    ({"status": "completed", "service_tier": "ultrafast"}, False),
    ([], False),
])
def test_the_test_call_must_be_served_at_the_tier(monkeypatch, answer: Any, works: bool) -> None:
    sent: dict[str, Any] = {}

    def post(url: str, **kwargs: Any) -> httpx.Response:
        sent.update(kwargs["json"], url=url)
        return httpx.Response(200, json=answer, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    assert openai.probe_openai_ultrafast(api_key="k", model="gpt-6.2-astra") is works
    assert sent["url"] == "https://api.openai.com/v1/responses"
    assert (sent["model"], sent["service_tier"], sent["store"]) == ("gpt-6.2-astra", "ultrafast", False)


def _row(model_id: str, prompt: int, output: int, cached: int) -> dict[str, Any]:
    def tier(limit: int | None, prompt: int, output: int, cached: int) -> dict[str, Any]:
        return {"max_prompt_tokens": limit, "input_token_price_per_m": prompt,
                "output_token_price_per_m": output, "cached_input_token_price_per_m": cached}

    native = model_id.removeprefix("openai/")
    return {
        "id": model_id, "upstream_id": native, "display_name": native, "title": native, "model_type": "chat",
        "input_modalities": ["text", "image"], "output_modalities": ["text"], "endpoints": ["chat/completions"],
        "status": 1, "routable": True, "context_length": 1_050_000, "max_output_tokens": 128_000,
        "input_token_price_per_m": prompt, "output_token_price_per_m": output, "cached_input_token_price_per_m": cached,
        "price_tiers": [tier(272_000, prompt, output, cached), tier(None, 2 * prompt, output * 3 // 2, 2 * cached)],
        "supported_features": ["function-calling", "reasoning-effort", "structured-output"],
    }


@pytest.fixture
def on_sale(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    serve_manifest_rows(monkeypatch, tmp_path, "openai", [
        _row(STANDARD, 8_000_000, 40_000_000, 400_000),
        _row(ULTRA, 24_000_000, 120_000_000, 1_200_000),
        _row(OLDER, 60_000_000, 300_000_000, 6_000_000),
    ])


def _cost(model_id: str, *, prompt: int, cached: int, output: int) -> int:
    endpoint = endpoint_for_id(f"{model_id}@openai/prepaid")
    assert endpoint is not None
    tier = endpoint.price_tiers[0]
    return (
        token_cost_microdollars(prompt - cached, tier.prompt_price_microdollars_per_million_tokens)
        + token_cost_microdollars(cached, tier.prompt_cached_price_microdollars_per_million_tokens)
        + token_cost_microdollars(output, tier.completion_price_microdollars_per_million_tokens)
    )


@pytest.mark.parametrize("asked", [None, "default"])
@pytest.mark.parametrize(("reported", "charged"), [(None, ULTRA), ("default", STANDARD), ("priority", STANDARD)])
def test_a_request_is_charged_at_the_tier_that_served_it(
    on_sale: None, asked: str | None, reported: str | None, charged: str,
) -> None:
    client = TestClient(create_app(Settings(environment="test"), init_observability=False))
    created = client.post("/v1/keys", headers={"x-trustedrouter-user": "ultrafast@example.com"}, json={"name": "k"})
    assert created.status_code == 201, created.text
    authorized = client.post("/v1/internal/gateway/authorize", json={
        "api_key_hash": created.json()["data"]["hash"], "model": ULTRA,
        "estimated_input_tokens": 1_000, "max_output_tokens": 1_000, "region": "us-central1",
        **({"service_tier": asked} if asked else {}),
    })
    assert authorized.status_code == 200, authorized.text
    hold = authorized.json()["data"]
    assert hold["endpoint_id"] == f"{ULTRA}@openai/prepaid"
    # The caller's word never lowers the hold: OpenAI decides the tier later.
    assert hold["estimated_cost_microdollars"] >= _cost(ULTRA, prompt=1_000, cached=0, output=1_000)
    settled = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": hold["authorization_id"], "actual_input_tokens": 1_000, "actual_output_tokens": 1_000,
        "cache_read_input_tokens": 400, "request_id": "r", "elapsed_seconds": 1.0,
        **({"service_tier": reported} if reported else {}),
    })
    assert settled.status_code == 200, settled.text
    assert settled.json()["data"]["cost_microdollars"] == _cost(charged, prompt=1_000, cached=400, output=1_000)


@pytest.mark.parametrize(("reported", "status"), [(None, "accepted"), ("default", "sync_required")])
def test_the_async_wire_hands_back_a_lowered_tier(env: Any, reported: str | None, status: str, monkeypatch) -> None:
    """Its snapshot holds the Ultrafast price alone."""
    from tests.test_async_settle_handler import call, prepare

    body = prepare(env)[0]
    chosen = body["terminal"]["selected_endpoint"]
    monkeypatch.setitem(OPENAI_ULTRAFAST_BASE_MODELS, chosen.partition("@")[0], STANDARD)
    assert chosen.partition("@")[2].startswith("openai/")
    body["observed"]["service_tier"] = reported
    assert json.loads(call(env, body).body)["data"]["acceptance"]["status"] == status


def test_the_base_price_outlives_the_base_route(on_sale: None, monkeypatch) -> None:
    from trusted_router import authorize_candidates, catalog_registry

    ultra, standard = (endpoint_for_id(f"{model}@openai/prepaid") for model in (ULTRA, STANDARD))
    assert ultra is not None and standard is not None
    lowered = authorize_candidates.openai_lowered_ultrafast_endpoint
    assert lowered(ultra, "default") == standard and lowered(ultra, None) is None and lowered(standard, "default") is None
    monkeypatch.setattr(authorize_candidates, "endpoint_for_id", lambda _id: None)
    archives = {"HELD_PREPAID_SETTLEMENT_ENDPOINTS": standard, "HELD_CHAT_SETTLEMENT_ROUTES": (None, standard),
                "DELISTED_CHAT_SETTLEMENT_ROUTES": (None, standard)}
    for table in archives:
        monkeypatch.setattr(catalog_registry, table, {})
    assert lowered(ultra, "default") is None
    for table, row in archives.items():
        with monkeypatch.context() as patch:
            patch.setattr(catalog_registry, table, {standard.id: row})
            assert lowered(ultra, "default") == standard
            # The archives hold no row for a caller's own key: it owes the same price.
            own = lowered(replace(ultra, id=f"{ULTRA}@openai/byok", usage_type="BYOK"), "default")
            assert own == replace(standard, id=f"{STANDARD}@openai/byok", usage_type="BYOK")


def test_no_name_for_it_reaches_openais_batch_api(on_sale: None) -> None:
    from trusted_router.routes.internal.gateway import _native_batch_eligibility
    from trusted_router.types import UsageType

    for model, eligible in ((STANDARD, True), (ULTRA, False)):
        endpoint = endpoint_for_id(f"{model}@openai/prepaid")
        assert endpoint is not None
        for requested in (model, f"{model}-2026-11-17"):
            assert _native_batch_eligibility(
                route_type="batch.native.chat.completions", retention_allowed=True, model_usage_type=UsageType.CREDITS,
                custom_model=None, broadcast_destinations=[], requested_model_id=requested, endpoint=endpoint,
            ) is eligible


def test_a_catalog_without_the_tier_does_not_list_it(on_sale: None) -> None:
    from trusted_router.catalog import MODEL_ENDPOINTS, MODELS
    from trusted_router.catalog_deployment import apply_gateway_admission_holds

    for region, listed in (("us-central1", True), ("aws-eu-west-1", False), ("azure-uaenorth", False)):
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("TR_SERVING_REGION", region)
            models, endpoints = dict(MODELS), dict(MODEL_ENDPOINTS)
            apply_gateway_admission_holds(models, endpoints)
        for model_id in OPENAI_ULTRAFAST_BASE_MODELS:
            assert any(e.model_id == model_id for e in endpoints.values()) is listed, (region, model_id)


def test_only_gateways_that_know_the_tier_serve_it() -> None:
    for model_id in OPENAI_ULTRAFAST_BASE_MODELS:
        assert provider_model_available_from_gateway_region("openai", model_id, "us-central1")
        for region in ("aws-eu-west-1", "azure-uaenorth"):
            assert not provider_model_available_from_gateway_region("openai", model_id, region)
    assert provider_model_available_from_gateway_region("openai", STANDARD, "aws-eu-west-1")


def test_the_long_speed_test_never_picks_a_route_it_cannot_afford(on_sale: None) -> None:
    routes = [("openai", ULTRA), ("openai", OLDER), ("openai", STANDARD)]
    costs = {route: bench.projected_cost(*route) for route in routes}
    assert all(costs.values())
    assert long_rounds.MAX_ROUND == fast_routes.MAX_CALL_COST
    affordable = {route for route, cost in costs.items() if cost and cost <= long_rounds.MAX_ROUND}
    assert ("openai", OLDER) not in affordable and ("openai", STANDARD) in affordable
    assert set(fast_routes.eligible(routes)) == affordable


def test_the_regular_speed_sweep_leaves_them_out(monkeypatch: pytest.MonkeyPatch, on_sale: None) -> None:
    from trusted_router.synthetic import throughput

    monkeypatch.setattr(throughput, "rotation_candidates", lambda **_kwargs: {"openai": [ULTRA, OLDER, STANDARD]})
    assert throughput._text_routes() == {"openai": [STANDARD]}
