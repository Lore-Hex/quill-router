import json

import httpx
import pytest

from scripts.pricing.catalog_pages import catalog_get
from scripts.pricing.openai_catalog import openai_model_price
from scripts.pricing.providers import (
    _direct_openai,
    baidu,
    inference_net,
    liquid,
    particle,
    primalabs,
)
from scripts.pricing.providers._metered_chat import normalize, public_id, verified_stream


def _row(native):
    return {"id": native, "context_length": 8192, "max_output_tokens": 1024,
            "input_modalities": ["text", "image"], "output_modalities": ["text"],
            "supported_endpoints": ["chat", "/v1/chat/completions"],
            "pricing": {"prompt": "0.00000015", "completion": "0.00000050",
                        "input_cache_read": "0.00000003"}}


def _particle(native):
    return {"id": native, "is_ready": True,
            "input_modalities": [{"type": "text", "supported_inputs": {
                "max_context_length": {"unit": "token", "value": 8192}},
                "pricing": [{"type": "prompt", "unit": "token", "cost_usd": "0.00000015"},
                            {"type": "cached_prompt", "unit": "token", "cost_usd": "0.00000003"}]}],
            "output_modalities": [{"type": "text", "streaming": True,
                                   "max_length": {"value": 1024, "unit": "token"},
                                   "pricing": [{"type": "completion", "unit": "token", "cost_usd": "0.0000005"}]}]}


def _events(native):
    return ["data: " + json.dumps({"model": native, "choices": [
        {"index": 0, "delta": {"content": "PONG"}, "finish_reason": "stop"}]}),
        'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}}',
        "data: [DONE]"]


@pytest.mark.parametrize("module,native,expected", [
    (particle, "deepseek-ai/DeepSeek-New", "deepseek/deepseek-new"),
    (primalabs, "primalabs-ai/Kimi-New", "moonshotai/kimi-new"),
    (liquid, "lfm9-1b", "liquid/lfm9-1b"),
    (inference_net, "glm-new", "z-ai/glm-new"),
    (baidu, "ernie-new", "baidu/ernie-new"),
])
def test_discover_and_serve_new_second_page_model(monkeypatch, tmp_path, module, native, expected):
    spec = module.CATALOG.spec
    adapter = _direct_openai.DirectOpenAIProvider(spec, manifest_path=tmp_path / "models.json")
    monkeypatch.setenv(adapter.api_key_envs[0], "fixture")
    seen = []

    def handle(request):
        assert request.headers["authorization"] == "Bearer fixture"
        seen.append(request.url.params.get("cursor"))
        if len(seen) == 1:
            return httpx.Response(200, json={"data": [{"id": "unserved", "is_ready": False}],
                                             "next_cursor": "more"})
        row = _particle(native) if module is particle else _row(native)
        return httpx.Response(200, json={"data": [row], "next_cursor": None})

    def fetch(url, extra_headers):
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            return catalog_get(client, url, headers=extra_headers).json()

    def post(url, **kwargs):
        assert kwargs["json"]["model"] == native
        assert kwargs["json"]["messages"] == [{"role": "user", "content": spec.canary_prompt}]
        if kwargs["json"]["stream"]:
            assert kwargs["json"]["stream_options"]["include_usage"] is True
            return httpx.Response(200, text="\n".join(_events(native)))
        return httpx.Response(200, json={"model": native, "choices": [{"message": {"content": "PONG"}}],
                                         "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}})

    monkeypatch.setattr(_direct_openai, "fetch_json", fetch)
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(liquid, "fetch_html", lambda url: (
        "LFM9-1B Text Input $0.15 / MTok cached $0.03 Output $0.50 / MTok"
        if url == liquid.RATE_CARD else "| `lfm9-1b` | Text | Text | [8,192](test) |"))
    result = adapter.fetch()
    assert seen == [None, "more"]
    assert adapter.upstream_id_map[expected] == native
    rate = result.prices[expected]
    assert (rate.prompt_micro_per_m, rate.tiers[0].prompt_cached_micro_per_m,
            rate.completion_micro_per_m) == (150000, 30000, 500000)
    adapter.write_provider_manifest(result)
    row, = json.loads(adapter.manifest_path.read_text())["models"]
    assert row["routable"] and row["upstream_id"] == native
    assert row["input_modalities"] == row["output_modalities"] == ["text"]


def test_default_particle_tier_only():
    row = _particle("deepseek-ai/deepseek-v41-flash-1017")
    normalized, = normalize("particle", [dict(row, service_tier="flex"), dict(row, is_ready=False), row])
    assert public_id("particle", normalized["id"]) == "deepseek/deepseek-v4.1-flash-1017"
    assert openai_model_price(normalized).prompt_micro_per_m == 150000
    row["pricing"] = [{"type": "request", "unit": "request"}]
    with pytest.raises(ValueError):
        normalize("particle", [row])


def test_particle_reads_the_us_list_and_tests_on_the_address_we_sell_from(monkeypatch, tmp_path):
    native = "deepseek-ai/deepseek-v41-flash-1017"
    # What each address answers while a model has capacity in the US only.
    lists = {
        "https://api.particle.ai/v1/models": [dict(_particle("z-ai/glm-5.3-flash"), is_ready=False)],
        "https://us.api.particle.ai/v1/models": [_particle(native)],
    }
    monkeypatch.setenv("PARTICLE_API_KEY", "fixture")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda url, **_kw: {"data": lists[url]})
    tested = []

    def post(url, **kwargs):
        body = kwargs["json"]
        tested.append((url, body["model"], body.get("stream", False)))
        if body.get("stream"):
            return httpx.Response(200, text="\n".join(_events(native)))
        return httpx.Response(200, json={"model": native, "choices": [{"message": {"content": "PONG"}}],
                                         "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}})

    monkeypatch.setattr(httpx, "post", post)
    adapter = _direct_openai.DirectOpenAIProvider(particle.CATALOG.spec, manifest_path=tmp_path / "models.json")
    result = adapter.fetch()
    chat = "https://api.particle.ai/v1/chat/completions"
    assert tested == [(chat, native, False), (chat, native, True)]
    adapter.write_provider_manifest(result)
    row, = json.loads(adapter.manifest_path.read_text())["models"]
    assert (row["id"], row["routable"]) == ("deepseek/deepseek-v4.1-flash-1017", True)


def test_stream_requires_exact_id_stop_usage_and_done():
    stream = _events("test")
    assert verified_stream(stream, "test")
    assert not verified_stream(stream, "other")
    assert not verified_stream(stream[:-1], "test")
    assert not verified_stream(stream[::2], "test")
    for old, new in [("12", "11"), ("stop", "length"), ("PONG", "wrong")]:
        assert not verified_stream([s.replace(old, new) for s in stream], "test")


@pytest.mark.parametrize("field,value", [("prompt", "NaN"), ("request", "1"),
                                          ("input_cache_read", "1"), ("completion", "0")])
def test_fail_closed_on_uncovered_tariff(field, value):
    row = _row("primalabs-ai/Ergo")
    row["pricing"][field] = value
    with pytest.raises(ValueError):
        normalize("primalabs", [row])


def test_do_not_merge_distinct_native_tariffs():
    rows = normalize("inference-net", [_row("moonshotai/kimi-k3-fast"), _row("kimi-k3-fast")])
    assert len({public_id("inference-net", row["id"]) for row in rows}) == 2


@pytest.mark.live_catalog
def test_standard_credits_only():
    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.catalog_data import PROVIDERS

    for slug in ("particle", "liquid", "primalabs"):
        provider = PROVIDERS[slug]
        assert provider.supports_prepaid and not provider.supports_byok
        assert not provider.provider_zero_data_retention and not provider.provider_confidential_compute
        assert not provider.provider_e2ee and provider.stores_content
        assert all(key.endswith("/prepaid") for key, ep in MODEL_ENDPOINTS.items() if ep.provider == slug)
