import json
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest

from scripts.pricing.manifest import hourly_canary_window
from scripts.pricing.openai_catalog import probe_openai_chat
from scripts.pricing.providers import _direct_openai, featherless


def test_hourly_batches_cover_the_queue_and_rotate_the_first_probe():
    ids = ["a", "b", "c", "d", "e"]

    def batch(hour, limit=2, candidates=ids):
        return hourly_canary_window(candidates, limit=limit, now=datetime.fromtimestamp(hour * 3600, UTC))

    assert all(len(set(batch(h))) == 2 for h in range(5))
    assert set().union(*(batch(h) for h in range(3))) == set(ids)
    assert batch(0) == batch(0, candidates=list(reversed(ids)))
    assert batch(0, 30)[0] != batch(1, 30)[0]
    assert batch(0, 0) == batch(0, candidates=[]) == ()


def row(model):
    return {"id": model, "available_on_current_plan": True, "context_length": 8192,
            "pricing": {"prompt": "0.000001", "completion": "0.000002"}}


@pytest.mark.parametrize("name", [
    "google/translategemma-12b-it", "microsoft/Phi-3.5-mini-instruct",
    "nvidia/AceMath-1.5B-Instruct", "ibm-granite/granite-3.3-8b-instruct",
    "upstage/SOLAR-10.7B-Instruct-v1.0",
])
def test_family_discovery_requires_exact_publisher_plan_limits_and_per_token_prices(name):
    source = row(name)
    assert featherless._is_discovery_candidate(source)
    for change in [{"id": "other/" + name.split("/")[1]}, {"id": name + "-GGUF"},
                   {"available_on_current_plan": False}, {"context_length": None},
                   {"pricing": {"input": 1, "output": 2}}, {"pricing": {"prompt": 0, "completion": 2}}]:
        assert not featherless._is_discovery_candidate(source | change)


def test_throttle_defers_unchecked_routes_without_losing_previous_results(monkeypatch, tmp_path):
    models = [f"google/test-{suffix}" for suffix in "abcdef"]
    spec = replace(featherless.CATALOG.spec, explicit_model_map={}, expected_models=(),
                   catalog_loader=lambda _: [row(model) for model in models], normalize_rows=None,
                   canary_batch_limit=3, operator_hold_reasons={models[-1]: "operator-hold"})
    path = tmp_path / "manifest.json"
    provider = _direct_openai.DirectOpenAIProvider(spec, manifest_path=path)
    monkeypatch.setenv("FEATHERLESS_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "hourly_canary_window", lambda ids, *, limit: sorted(ids)[:limit])
    calls = []

    def post(url, *, json, **kwargs):
        model = json["model"]
        calls.append(model)
        if len(calls) == 2:
            return httpx.Response(429)
        message = {"content": "PONG"} if model != models[2] else {"content": "", "reasoning": "thinking"}
        return httpx.Response(200, json={"model": models[0] if model == models[3] else model,
            "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
            "choices": [{"message": message}]})

    monkeypatch.setattr(httpx, "post", post)

    def refresh():
        result = provider.fetch()
        provider.write_provider_manifest(result)
        return {entry["id"]: entry for entry in json.loads(path.read_text())["models"]}

    first = refresh()
    assert calls == models[:2]
    assert first[models[0]]["routable"] is True
    assert all(first[m]["routable"] is False and first[m]["routable_reason"] == "awaiting-canary"
               for m in models[1:-1])
    assert first[models[-1]]["routable_reason"] == "operator-hold"
    second = refresh()
    assert calls[2:] == models[1:4]
    assert all(second[m]["routable"] is True for m in models[:2])
    assert all(second[m]["routable_reason"] == "provider-canary-failed" for m in models[2:4])
    assert second[models[4]]["routable_reason"] == "awaiting-canary"
    assert second[models[-1]]["routable_reason"] == "operator-hold"


def test_existing_unbounded_probes_treat_429_as_unsuccessful(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(429))
    assert not probe_openai_chat(base_url="https://example.test", api_key="test", model="test")
