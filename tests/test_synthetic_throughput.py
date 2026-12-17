from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from tests.real_time_free import FakeTimeLoop
from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.config import Settings
from trusted_router.money import token_cost_microdollars
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214, MAPLE_UNCENSORED_1214_MODEL_ID
from trusted_router.storage_models import ProviderBenchmarkSample
from trusted_router.synthetic import cli as cli_module
from trusted_router.synthetic import throughput as throughput_module
from trusted_router.synthetic.probes import (
    SyntheticTarget,
    provider_throughput_probe,
    rotation_candidates,
)
from trusted_router.synthetic.throughput import (
    THROUGHPUT_ANCHOR_MODELS,
    THROUGHPUT_ANCHOR_ROUTES,
    THROUGHPUT_BATCH_LIMIT,
    THROUGHPUT_COMPARISON_MODELS,
    THROUGHPUT_INTERVAL_SECONDS,
    THROUGHPUT_SWEEP_LIMIT,
    choose_throughput_target,
    projected_monthly_cost_microdollars,
    throughput_batch,
    throughput_candidates,
)


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def test_top_200_throughput_routes_are_deterministic_and_provider_complete() -> None:
    first = throughput_candidates(limit=200)
    second = throughput_candidates(limit=200)
    pool = rotation_candidates(
        include_task_input=False, extra_featherless_models=frozenset(THROUGHPUT_COMPARISON_MODELS),
    )

    assert first == second
    assert len(first) == min(200, sum(len(models) for models in pool.values()))
    assert len(first) == len(set(first))
    assert {provider for provider, _ in first} == set(pool)
    for route in THROUGHPUT_ANCHOR_ROUTES:
        if route[1] in pool.get(route[0], []):
            assert route in first
    available_models = {model for models in pool.values() for model in models}
    for anchor in THROUGHPUT_ANCHOR_MODELS:
        if anchor in available_models:
            assert any(model == anchor for _, model in first)
    assert all(model in pool[provider] for provider, model in first)


def test_throughput_route_anchors_pin_hosts_and_skip_missing_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import provider_ranking

    pool = {
        "preferred": ["fixture/target", "fixture/comparison", "fixture/filler"],
        "pinned": ["fixture/breadth", "fixture/target"],
    }
    monkeypatch.setattr(throughput_module, "_text_routes", lambda: pool)
    monkeypatch.setattr(throughput_module, "_used_routes", set)
    monkeypatch.setattr(
        throughput_module,
        "_model_importance",
        lambda _routes: {"fixture/breadth": 20, "fixture/comparison": 10, "fixture/filler": 5},
    )
    monkeypatch.setattr(throughput_module, "_model_release_epochs", lambda: {})
    monkeypatch.setattr(throughput_module, "credits_endpoint_prices", lambda *_args: (1, 1))
    monkeypatch.setattr(
        provider_ranking,
        "measured_provider_rank",
        lambda provider, _metric: 0 if provider == "preferred" else 1,
    )
    monkeypatch.setattr(throughput_module, "THROUGHPUT_ANCHOR_MODELS", ("fixture/target",))
    monkeypatch.setattr(
        throughput_module,
        "THROUGHPUT_ANCHOR_ROUTES",
        (
            ("missing", "fixture/target"),
            ("pinned", "fixture/missing"),
            ("pinned", "fixture/breadth"),
            ("pinned", "fixture/target"),
            ("pinned", "fixture/target"),
        ),
    )

    # Breadth uses higher-scored models. The pinned host comes next, even
    # though the model anchor's route_key still prefers the other provider.
    expected = [
        ("pinned", "fixture/breadth"),
        ("preferred", "fixture/comparison"),
        ("pinned", "fixture/target"),
        ("preferred", "fixture/target"),
        ("preferred", "fixture/filler"),
    ]
    for limit in (0, 1, 2, 3, 4, 5, 200):
        selected = throughput_candidates(limit=limit)
        assert selected == expected[:limit]
        assert len(selected) == min(limit, 5)
        assert len(selected) == len(set(selected))


def test_usage_and_diversity_precede_repeated_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = {"a": ["top", "new", "quiet", "used"], "b": ["top", "new"]}
    monkeypatch.setattr(throughput_module, "_text_routes", lambda: pool)
    monkeypatch.setattr(throughput_module, "_used_routes", lambda: {("a", "used"), ("z", "gone")})
    monkeypatch.setattr(throughput_module, "_model_importance", lambda _: {"top": 10})
    monkeypatch.setattr(throughput_module, "_model_release_epochs", lambda: {"new": 100})
    selected = throughput_candidates(limit=None)
    assert selected[:3] == [("a", "top"), ("b", "top"), ("a", "used")]
    assert [model for _, model in selected[3:]] == ["new", "quiet", "new"]
    assert len(set(selected)) == 6


def test_regular_sweep_interleaves_comparison_hosts_after_usage_and_breadth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = {p: ["anchor", "popular", "first", "second", "quiet"] for p in ("c", "b", "a")}
    monkeypatch.setattr(throughput_module, "_text_routes", lambda: pool)
    monkeypatch.setattr(throughput_module, "_used_routes", lambda: {("c", "quiet"), ("a", "first")})
    monkeypatch.setattr(throughput_module, "THROUGHPUT_COMPARISON_MODELS", ("first", "second", "gone"))
    priority = {name: i for i, name in enumerate(pool["a"])}
    monkeypatch.setattr(throughput_module, "_route_key", lambda _: lambda r: (priority[r[1]], r[0]))

    inventory = throughput_candidates(limit=None)
    assert inventory[:3] == [(p, "anchor") for p in ("a", "b", "c")]
    assert set(inventory[3:7]) == {("a", "first"), ("c", "quiet"), ("a", "popular"), ("a", "second")}
    assert inventory[7:11] == [("b", "first"), ("b", "second"), ("c", "first"), ("c", "second")]
    assert throughput_candidates(limit=9) == inventory[:9]
    assert len(inventory) == len(set(inventory)) == 15
    assert inventory.index(("b", "popular")) >= 11


def test_single_token_decision_is_uptime_only() -> None:
    model = "nvidia/nemotron-3.5-decision"
    assert model in rotation_candidates()["crusoe"]
    assert model not in rotation_candidates(include_task_input=False)["crusoe"]
    assert ("crusoe", model) not in throughput_candidates(limit=None)


def test_deepseek_1214_replaces_1017_without_losing_comparison_hosts_to_catalog_growth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = "deepseek/deepseek-v4.1-flash-1017"
    current = DEEPSEEK_FLASH_1214
    variants = [
        *(current + suffix for suffix in ("-fast", "-ultrafast", "-us", "-ultra", "-ultra-chat")),
        MAPLE_UNCENSORED_1214_MODEL_ID,
        "lyber/deepseek-v4.1-flash-1214-abliterated",
    ]
    pins = {(p, current) for p in ("wafer", "pearl", "engy", "sail-research")}
    assert pins <= set(THROUGHPUT_ANCHOR_ROUTES)
    assert current in throughput_module.THROUGHPUT_ALL_HOSTS_MODELS
    reviewed = {current, *variants}
    assert reviewed <= set(THROUGHPUT_COMPARISON_MODELS)
    assert old not in THROUGHPUT_COMPARISON_MODELS
    assert all(model != old for _, model in THROUGHPUT_ANCHOR_ROUTES)

    # A full sweep of higher-ranked distinct models would push every extra
    # host out of the fixed slots. Keep a used 1017 route but do not pin it.
    filler = [f"a/{i:04}" for i in range(THROUGHPUT_SWEEP_LIMIT)]
    pool = {p: [filler[0], old, current] for p in ("wafer", "engy", "featherless", "maple")}
    pool["maple"].extend(filler[1:] + variants)
    pool["lithosai"] = [filler[0], current, current + "-fast"]
    monkeypatch.setattr(throughput_module, "_text_routes", lambda: pool)
    monkeypatch.setattr(throughput_module, "_route_key", lambda _: lambda r: (r[1], r[0]))
    monkeypatch.setattr(throughput_module, "_used_routes", lambda: {("wafer", old)})

    inventory = throughput_candidates(limit=None)
    eligible = {(p, m) for p, models in pool.items() for m in models}
    assert len(inventory) == len(eligible) and set(inventory) == eligible
    fixed = set(inventory[:throughput_module._fixed_slots(THROUGHPUT_SWEEP_LIMIT)])
    assert {(p, m) for p, m in eligible if m in reviewed} <= fixed
    assert {(p, m) for p, m in fixed if m == old} == {("wafer", old)}
    # Overflow still visits new models before unprioritized repeat hosts.
    assert inventory.index(("maple", filler[-1])) < inventory.index(("engy", old))


def test_text_inventory_excludes_image_outputs_and_task_requests() -> None:
    from trusted_router.catalog import MODELS, offers_chat

    pool = rotation_candidates(
        include_task_input=False, extra_featherless_models=frozenset(THROUGHPUT_COMPARISON_MODELS),
    )
    standard = rotation_candidates(include_task_input=False)
    extras = {(p, m) for p, models in pool.items() for m in models if m not in standard.get(p, [])}
    assert extras <= {("featherless", m) for m in THROUGHPUT_COMPARISON_MODELS}
    assert DEEPSEEK_FLASH_1214 in THROUGHPUT_COMPARISON_MODELS
    inventory = throughput_candidates(limit=None)
    assert set(inventory) == {
        (provider, model) for provider, models in pool.items() for model in models
        if offers_chat(MODELS[model]) and not MODELS[model].hidden_public_metadata
        and MODELS[model].output_modalities == ("text",)
    }
    assert len(inventory) == len(set(inventory))
    assert throughput_candidates() == inventory[:THROUGHPUT_SWEEP_LIMIT]


@pytest.mark.parametrize("batch_size", [2, 4])
def test_sweeps_cover_long_tail_without_extra_hot_slots(batch_size: int) -> None:
    inventory = [("host", str(i)) for i in range(1171)]
    ticks = 800 // batch_size

    def batch(tick: int) -> list[tuple[str, str]]:
        return throughput_batch(
            inventory, limit=800, batch_size=batch_size, interval_seconds=300,
            now_epoch_seconds=300 * tick + 8,
        )

    seen = set()
    for sweep in range(4):
        groups = [batch(sweep * ticks + tick) for tick in range(ticks)]
        assert all(len(group) == batch_size for group in groups)
        selected = {route for group in groups for route in group}
        assert len(selected) == 800
        assert selected.issuperset(inventory[:640])
        seen.update(selected)
    assert seen == set(inventory)
    assert batch(0) == inventory[:800:ticks]


@pytest.mark.parametrize("size", [0, 1, 3, 4, 5, 797, 799, 800])
def test_short_or_partial_sweep_never_wraps_inside_a_batch(size: int) -> None:
    inventory = [("host", str(i)) for i in range(size)]
    selected = [
        route for tick in range(max(1, (size + 3) // 4))
        for route in throughput_batch(
            inventory, limit=800, batch_size=4, interval_seconds=300, now_epoch_seconds=tick * 300,
        )
    ]
    assert sorted(selected) == sorted(inventory)
    with pytest.raises(ValueError, match="batch_size"):
        throughput_batch(inventory, limit=800, batch_size=5, interval_seconds=300)


def test_throughput_round_robin_visits_every_route_once_per_cycle() -> None:
    candidates = [("a", "a/1"), ("b", "b/1"), ("c", "c/1")]
    picks = [
        choose_throughput_target(
            candidates,
            now_epoch_seconds=float(slot * 120),
            interval_seconds=120,
        )
        for slot in range(6)
    ]
    assert picks == [*candidates, *candidates]
    assert choose_throughput_target([]) is None
    with pytest.raises(ValueError, match="interval_seconds"):
        choose_throughput_target(candidates, interval_seconds=0)
    assert THROUGHPUT_INTERVAL_SECONDS == 60


def test_monthly_full_cap_cost_prices_every_probe_at_its_routes_credits_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fixture routes: the projection holds for any prices, and what today's
    # top routes charge is provider state.
    for provider, model, prompt_price, completion_price in (
        ("cerebras", "fixture/throughput-a", 1_000_000, 3_000_000),
        ("novita", "fixture/throughput-b", 250_000, 2_000_000),
    ):
        route = ModelEndpoint(
            id=f"{model}@{provider}/prepaid",
            model_id=model,
            provider=provider,
            usage_type="Credits",
            prompt_price_microdollars_per_million_tokens=prompt_price,
            completion_price_microdollars_per_million_tokens=completion_price,
        )
        monkeypatch.setitem(MODEL_ENDPOINTS, route.id, route)
    candidates = [
        ("cerebras", "fixture/throughput-a"),
        ("novita", "fixture/throughput-b"),
        # No Credits route: it costs nothing and still takes its turn.
        ("cerebras", "fixture/unrouted"),
    ]

    # A probe is 64 input and 512 output tokens: 64 + 1,536 microdollars on
    # the first route and 16 + 1,024 on the second. A month of one probe a
    # minute is 43,200 probes, 14,400 cycles of the three candidates.
    assert projected_monthly_cost_microdollars(candidates) == (1_600 + 1_040) * 14_400
    assert projected_monthly_cost_microdollars(
        candidates[:2], interval_seconds=300, days=1, routes_per_run=2,
    ) == (1_600 + 1_040) * 288


@pytest.mark.provider_health
def test_reviewed_comparisons_fit_every_regular_sweep() -> None:
    inventory = throughput_candidates(limit=None)
    fixed = throughput_module._fixed_slots(min(THROUGHPUT_SWEEP_LIMIT, len(inventory)))
    comparisons = {route for route in inventory if route[1] in THROUGHPUT_COMPARISON_MODELS}
    assert comparisons <= set(inventory[:fixed])


@pytest.mark.provider_health
def test_expanded_schedule_stays_inside_reviewed_budget() -> None:
    inventory = throughput_candidates(limit=None)
    assert all(throughput_module.credits_endpoint_prices(*route) for route in inventory)
    projected = projected_monthly_cost_microdollars(
        inventory, interval_seconds=300, routes_per_run=2,
        sweep_limit=THROUGHPUT_SWEEP_LIMIT, input_tokens=96, output_tokens=2_000,
    )
    assert 0 < projected <= 150_000_000


@pytest.mark.provider_health
def test_top_200_monthly_full_cap_cost_stays_inside_reviewed_budget() -> None:
    """Live provider state: today's top routes and their prices set the
    projection, and a host raising a price can lift it past the reviewed
    budget. provider-catalog-health.yml reports it hourly, and the price
    refresh does not wait on it."""
    candidates = throughput_candidates(limit=200)
    projected = throughput_module.projected_monthly_schedule_cost_microdollars(
        candidates, throughput_module.throughput_hot_candidates(),
    )

    assert projected > 0
    assert projected <= 150_000_000


@pytest.mark.asyncio
async def test_throughput_probe_measures_effective_end_to_end_speed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A sample is priced at the served route's Credits price. The route is a
    # fixture: whether Cerebras lists the model today is provider state.
    route = ModelEndpoint(
        id="cerebras/gpt-oss-120b@cerebras/prepaid",
        model_id="cerebras/gpt-oss-120b",
        provider="cerebras",
        usage_type="Credits",
        upstream_id="gpt-oss-120b",
        prompt_price_microdollars_per_million_tokens=400_000,
        completion_price_microdollars_per_million_tokens=800_000,
    )
    for endpoint_id, endpoint in list(MODEL_ENDPOINTS.items()):
        if (endpoint.provider, endpoint.model_id) == (route.provider, route.model_id):
            monkeypatch.delitem(MODEL_ENDPOINTS, endpoint_id)
    monkeypatch.setitem(MODEL_ENDPOINTS, route.id, route)
    captured: list[dict[str, Any]] = []
    chunks = [
        b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"benchmark "}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"benchmark "}}]}\n\n',
        (
            b'data: {"choices":[{"delta":{},"finish_reason":"length"}],'
            b'"usage":{"prompt_tokens":19,"completion_tokens":251,'
            b'"total_tokens":270}}\n\n'
        ),
        b"data: [DONE]\n\n",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={
                "x-trustedrouter-provider": "cerebras",
                "x-trustedrouter-served-model": "cerebras/gpt-oss-120b",
            },
            stream=_ChunkStream(chunks),
        )

    clock = iter([0.0, 0.1, 0.2, 0.7, 0.8, 0.9, 1.0])
    target = SyntheticTarget(
        "throughput",
        "https://api.trustedrouter.com/v1",
        "us-central1",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sample = await provider_throughput_probe(
            client,
            target,
            monitor_region="us-central1",
            api_key="sk-test",  # noqa: S106 - test placeholder.
            provider="cerebras",
            model="cerebras/gpt-oss-120b",
            clock=lambda: next(clock),
        )

    assert sample.status == "success"
    assert sample.source == "synthetic_throughput"
    assert sample.input_tokens == 19
    assert sample.output_tokens == 251
    assert sample.first_token_milliseconds == 200
    assert sample.ttfb_milliseconds == 100
    assert sample.elapsed_milliseconds == 1000
    assert sample.speed_tokens_per_second == 251.0
    assert sample.total_cost_microdollars == (
        token_cost_microdollars(19, 400_000) + token_cost_microdollars(251, 800_000)
    )
    assert sample.finish_reason == "length"
    assert captured[0]["max_tokens"] == 512
    assert captured[0]["stream_options"] == {"include_usage": True}
    assert captured[0]["provider"] == {"only": ["cerebras"]}
    assert captured[0]["metadata"]["trustedrouter_probe"] == "throughput"


@pytest.mark.parametrize(
    ("reported_tokens", "reasoning_tokens", "valid"),
    [
        (0, 0, False),
        (1, 0, True),
        (1, 1, False),
        (473, 0, True),
        (476, 120, True),
        (512, 0, True),
        (767, 0, True),
        (768, 0, True),
        (1000, 0, True),
        (1000, 120, True),
        (2000, 0, True),
        (2000, 2000, False),
        (2001, 0, True),
        (2005, 0, True),
    ],
)
@pytest.mark.asyncio
async def test_long_task_uses_reported_output_not_requested_cap(
    reported_tokens: int, reasoning_tokens: int, valid: bool,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["max_tokens"] == 2000
        prompt = body["messages"][0]["content"]
        assert "handbook for new library volunteers" in prompt
        assert len(prompt.split("Topics: ")[1].split(", ")) == 9
        assert body["provider"] == {"only": ["cerebras"]}
        assert body["metadata"]["trustedrouter_probe"] == "throughput"
        assert body["stream_options"] == {"include_usage": True}
        last = {
            "choices": [{"finish_reason": "length" if reported_tokens >= 2000 else "stop"}],
            "usage": {
                "prompt_tokens": 70,
                "completion_tokens": reported_tokens,
                "completion_tokens_details": {"reasoning_tokens": reasoning_tokens},
            },
        }
        return httpx.Response(200, stream=_ChunkStream([
            b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"Guide"}}]}\n\n',
            f"data: {json.dumps(last)}\n\n".encode(),
        ]))

    clock = iter([0.0, 0.1, 0.4, 10.0, 10.0])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sample = await provider_throughput_probe(
            client, SyntheticTarget("throughput", "https://api.trustedrouter.com/v1", "us-central1"),
            monitor_region="us-central1", api_key="fixture",  # noqa: S106
            provider="cerebras", model="cerebras/gpt-oss-120b",
            max_tokens=2000, clock=lambda: next(clock),
        )

    assert sample.output_tokens == reported_tokens
    assert sample.ttfb_milliseconds == 100
    assert sample.first_token_milliseconds == 400
    if not valid:
        assert sample.status == "unsupported"
        assert sample.error_type == "insufficient_throughput_sample"
        assert sample.speed_tokens_per_second is None
    else:
        assert sample.status == "success"
        assert sample.speed_tokens_per_second == reported_tokens / 10


@pytest.mark.asyncio
async def test_throughput_probe_accepts_buffered_sse_without_inflating_speed() -> None:
    chunks = [
        (
            b'data: {"choices":[{"delta":{"content":"benchmark benchmark"}}]}\n\n'
            b'data: {"choices":[{"delta":{},"finish_reason":"length"}],'
            b'"usage":{"prompt_tokens":20,"completion_tokens":200}}\n\n'
            b"data: [DONE]\n\n"
        )
    ]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "x-trustedrouter-provider": "cerebras",
                "x-trustedrouter-served-model": "cerebras/gpt-oss-120b",
            },
            stream=_ChunkStream(chunks),
        )

    clock = iter([0.0, 0.25, 5.0])
    target = SyntheticTarget(
        "throughput",
        "https://api.trustedrouter.com/v1",
        "us-central1",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sample = await provider_throughput_probe(
            client,
            target,
            monitor_region="us-central1",
            api_key="sk-test",  # noqa: S106 - test placeholder.
            provider="cerebras",
            model="cerebras/gpt-oss-120b",
            clock=lambda: next(clock),
        )

    assert sample.status == "success"
    assert sample.first_token_milliseconds == 250
    assert sample.elapsed_milliseconds == 5000
    assert sample.speed_tokens_per_second == 40.0


@pytest.mark.asyncio
async def test_throughput_probe_counts_short_completions_using_actual_elapsed_time() -> None:
    chunks = [
        b'data: {"choices":[{"delta":{"content":"benchmark "}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"benchmark "}}]}\n\n',
        (
            b'data: {"choices":[{"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":12,"completion_tokens":64}}\n\n'
        ),
    ]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_ChunkStream(chunks))

    clock = iter([0.0, 0.1, 0.4, 0.5, 0.6])
    target = SyntheticTarget(
        "throughput",
        "https://api.trustedrouter.com/v1",
        "us-central1",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sample = await provider_throughput_probe(
            client,
            target,
            monitor_region="us-central1",
            api_key="sk-test",  # noqa: S106 - test placeholder.
            provider="cerebras",
            model="cerebras/gpt-oss-120b",
            clock=lambda: next(clock),
        )

    assert sample.status == "success"
    assert sample.source == "synthetic_throughput"
    assert sample.error_type is None
    assert sample.input_tokens == 12
    assert sample.output_tokens == 64
    assert sample.elapsed_milliseconds == 600
    assert sample.speed_tokens_per_second == 106.667


@pytest.mark.asyncio
async def test_throughput_probe_errors_keep_separate_provenance() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"type": "rate_limit", "message": "capacity", "status": 429}},
        )

    target = SyntheticTarget(
        "throughput",
        "https://api.trustedrouter.com/v1",
        "us-central1",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sample = await provider_throughput_probe(
            client,
            target,
            monitor_region="us-central1",
            api_key="sk-test",  # noqa: S106 - test placeholder.
            provider="cerebras",
            model="cerebras/gpt-oss-120b",
        )

    assert sample.status == "error"
    assert sample.source == "synthetic_throughput"
    assert sample.error_type == "rate_limit"
    assert sample.error_status == 429


@pytest.mark.parametrize(("total_timeout", "step"), [(2.5, 1.0), (0.01, 0.004)])
def test_throughput_probe_has_a_total_wall_clock_deadline(
    total_timeout: float, step: float
) -> None:
    class _SlowStream(httpx.AsyncByteStream):
        def __init__(self, delays: list[float], finish: bool) -> None:
            self._delays = delays
            self._finish = finish

        async def __aiter__(self) -> AsyncIterator[bytes]:
            for delay in self._delays:
                await asyncio.sleep(delay)
                yield b'data: {"choices":[{"delta":{"content":"benchmark"}}]}\n\n'
            if self._finish:
                yield (
                    b'data: {"choices":[{"finish_reason":"stop"}],'
                    b'"usage":{"prompt_tokens":12,"completion_tokens":64}}\n\n'
                )

    target = SyntheticTarget(
        "throughput",
        "https://api.trustedrouter.com/v1",
        "us-central1",
    )

    async def probe(delays: list[float], *, finish: bool) -> tuple[ProviderBenchmarkSample, float]:
        loop = asyncio.get_running_loop()

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_SlowStream(delays, finish))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            began = loop.time()
            sample = await provider_throughput_probe(
                client,
                target,
                monitor_region="us-central1",
                api_key="sk-test",  # noqa: S106 - test placeholder.
                provider="slow-provider",
                model="slow/model",
                total_timeout_seconds=total_timeout,
                clock=loop.time,
            )
            return sample, loop.time() - began

    # Not even the first read arrives before the limit.
    first_sample, first_took = asyncio.run(
        probe([total_timeout + 1.0], finish=False), loop_factory=FakeTimeLoop
    )
    assert first_took == pytest.approx(total_timeout)
    assert first_sample.status == "error"
    assert first_sample.source == "synthetic_throughput"
    assert first_sample.error_type == "TimeoutError"
    assert first_sample.error_status is None

    # No single read exceeds the limit, while the whole stream runs past it.
    sample, took = asyncio.run(probe([step] * 10, finish=False), loop_factory=FakeTimeLoop)
    assert took == pytest.approx(total_timeout)
    assert sample.status == "error"
    assert sample.source == "synthetic_throughput"
    assert sample.error_type == "TimeoutError"
    assert sample.error_status is None

    # Finishing just before the limit succeeds.
    just_before = total_timeout - 0.001
    ok_sample, ok_took = asyncio.run(
        probe([just_before], finish=True), loop_factory=FakeTimeLoop
    )
    assert ok_took == pytest.approx(just_before)
    assert ok_sample.status == "success"


@pytest.mark.asyncio
async def test_throughput_pass_runs_in_configured_region_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def fake_probe_pass(**_kwargs: Any) -> list[Any]:
        return []

    async def fake_throughput_pass(**kwargs: Any) -> list[ProviderBenchmarkSample]:
        calls.append(str(kwargs["monitor_region"]))
        return [_benchmark_sample()]

    monkeypatch.setattr(cli_module, "_one_probe_pass", fake_probe_pass)
    monkeypatch.setattr(cli_module, "_throughput_pass", fake_throughput_pass)
    settings = Settings(environment="test", sentry_dsn=None)

    us_samples, us_benchmarks = await cli_module._probe_and_rotation_pass(
        settings=settings,
        monitor_region="us-central1",
        control_plane="https://trustedrouter.com",
        internal_token=None,
        api_key="sk-test",  # noqa: S106 - test placeholder.
        timeout=httpx.Timeout(1),
        rotation_enabled=False,
        rotation_per_pass=0,
        rotation_rng=__import__("random").Random(0),  # noqa: S311
        throughput_enabled=True,
        throughput_region="us-central1",
    )
    eu_samples, eu_benchmarks = await cli_module._probe_and_rotation_pass(
        settings=settings,
        monitor_region="europe-west4",
        control_plane="https://trustedrouter.com",
        internal_token=None,
        api_key="sk-test",  # noqa: S106 - test placeholder.
        timeout=httpx.Timeout(1),
        rotation_enabled=False,
        rotation_per_pass=0,
        rotation_rng=__import__("random").Random(0),  # noqa: S311
        throughput_enabled=True,
        throughput_region="us-central1",
    )

    assert us_samples == []
    assert len(us_benchmarks) == 1
    assert eu_samples == []
    assert eu_benchmarks == []
    assert calls == ["us-central1"]


@pytest.mark.asyncio
async def test_throughput_pass_caps_model_deadline_to_job_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, float] = {}

    class _Deadlines:
        completion_seconds = 900.0

    async def fake_probe(
        _client: httpx.AsyncClient,
        _target: SyntheticTarget,
        **kwargs: Any,
    ) -> ProviderBenchmarkSample:
        captured["total_timeout_seconds"] = float(kwargs["total_timeout_seconds"])
        return _benchmark_sample()

    monkeypatch.setattr(cli_module, "throughput_candidates", lambda limit: [("slow", "slow/model")])
    monkeypatch.setattr(
        cli_module,
        "choose_throughput_targets",
        lambda _candidates, **_kwargs: [("slow", "slow/model")],
    )
    monkeypatch.setattr(cli_module, "model_deadlines", lambda *_args, **_kwargs: _Deadlines())
    monkeypatch.setattr(cli_module, "provider_throughput_probe", fake_probe)

    result = await cli_module._throughput_pass(
        settings=Settings(environment="test", sentry_dsn=None),
        monitor_region="us-central1",
        api_key="sk-test",  # noqa: S106 - test placeholder.
        route_limit=200,
        max_tokens=512,
        timeout_seconds=90.0,
        timeout_ceiling_seconds=210.0,
        interval_seconds=300,
    )

    assert len(result) == 1
    assert captured["total_timeout_seconds"] == 210.0


@pytest.mark.asyncio
async def test_throughput_batch_is_concurrent_and_retains_successful_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = [("cerebras", f"test/{i}") for i in range(4)]
    monkeypatch.setattr(cli_module, "throughput_candidates", lambda **_: routes)
    ready = asyncio.Barrier(4)
    entered = set()

    async def probe(_client: Any, _target: Any, **kwargs: Any) -> ProviderBenchmarkSample:
        entered.add((kwargs["provider"], kwargs["model"]))
        await ready.wait()
        if kwargs["model"] == "test/0":
            raise ValueError("worker error")
        return _benchmark_sample()

    monkeypatch.setattr(cli_module, "provider_throughput_probe", probe)
    failures: list[BaseException] = []
    async with asyncio.timeout(10):
        results = await cli_module._throughput_pass(
            settings=Settings(environment="test", sentry_dsn=None),
            monitor_region="us-central1", api_key="sk-test",  # noqa: S106
            route_limit=800, routes_per_run=THROUGHPUT_BATCH_LIMIT, interval_seconds=300, errors=failures,
            max_tokens=512,
            timeout_seconds=90, timeout_ceiling_seconds=210,
        )
    assert entered == set(routes)
    assert len(results) == 3
    assert len(failures) == 1 and isinstance(failures[0], ValueError)


@pytest.mark.asyncio
async def test_throughput_only_cli_skips_every_health_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    benchmark_posts: list[dict[str, Any]] = []

    async def forbidden_probe(**_kwargs: Any) -> list[Any]:
        raise AssertionError("throughput-only mode must not run health probes")

    async def fake_throughput_pass(**kwargs: Any) -> list[ProviderBenchmarkSample]:
        assert kwargs["route_limit"] == 800
        assert kwargs["routes_per_run"] == 4
        assert kwargs["hot_per_run"] == 3
        if benchmark_posts:
            kwargs["errors"].append(RuntimeError("failed sibling"))
        return [_benchmark_sample()]

    class _Response:
        status_code = 200
        text = '{"data":{"recorded":1}}'

    class _Client:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> _Response:
            assert url.endswith("/v1/internal/synthetic/benchmark")
            assert kwargs["headers"]["x-trustedrouter-internal-token"] == "observer-only"
            benchmark_posts.append(kwargs["json"])
            return _Response()

    settings = Settings(
        environment="test",
        sentry_dsn=None,
        internal_gateway_token="billing-only",  # noqa: S106 - test placeholder.
        observer_internal_token="observer-only",  # noqa: S106 - test placeholder.
        synthetic_monitor_api_key="sk-test",  # noqa: S106 - test placeholder.
    )
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "_one_probe_pass", forbidden_probe)
    monkeypatch.setattr(cli_module, "rotation_pass", forbidden_probe)
    monkeypatch.setattr(cli_module, "_throughput_pass", fake_throughput_pass)
    monkeypatch.setattr(cli_module.httpx, "AsyncClient", _Client)
    monkeypatch.setenv("TR_SYNTHETIC_MONITOR_REGION", "us-central1")
    monkeypatch.setenv("TR_SYNTHETIC_ROTATION_ENABLED", "true")
    monkeypatch.setenv("TR_SYNTHETIC_MINUTE_ROTATION", "true")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_ENABLED", "true")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_ONLY", "true")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_ROUTES_PER_RUN", "4")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_HOT_PER_RUN", "3")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_REGION", "us-central1")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_ROUTE_LIMIT", "800")

    assert await cli_module.run() == 0
    assert len(benchmark_posts) == 1
    assert benchmark_posts[0]["samples"][0]["source"] == "synthetic_throughput"
    assert await cli_module.run() == 1
    assert len(benchmark_posts) == 2


def _benchmark_sample() -> ProviderBenchmarkSample:
    return ProviderBenchmarkSample(
        id="bench-throughput-test",
        model="cerebras/gpt-oss-120b",
        provider="cerebras",
        provider_name="Cerebras",
        status="success",
        usage_type="Credits",
        streamed=True,
        speed_tokens_per_second=500.0,
        source="synthetic_throughput",
    )


def test_hot_tier_priorities_cap_missing_and_determinism(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router import provider_ranking

    pool = {
        "best": ["all", "anchor", "popular"],
        "pinned": ["all", "anchor"],
        "fast": ["popular", "fast-only"],
        "ranked": ["all", "popular", "ranked-only"],
        "unranked": ["other"],
    }
    monkeypatch.setattr(throughput_module, "rotation_candidates", lambda *, include_task_input: pool if not include_task_input else {})
    monkeypatch.setattr(throughput_module, "THROUGHPUT_ALL_HOSTS_MODELS", ("all", "absent"))
    monkeypatch.setattr(throughput_module, "THROUGHPUT_ANCHOR_ROUTES", (("pinned", "anchor"), ("missing", "all")))
    monkeypatch.setattr(throughput_module, "THROUGHPUT_ANCHOR_MODELS", ("anchor", "missing"))
    monkeypatch.setattr(throughput_module, "THROUGHPUT_FAST_PROVIDERS", ("fast", "missing"))
    monkeypatch.setattr(throughput_module, "_model_importance", lambda _: {"popular": 1_000, "other": 999, "missing": 1_000, "absent": 1_000})
    monkeypatch.setattr(throughput_module, "_model_release_epochs", lambda: {"fast-only": 2, "ranked-only": 1})
    monkeypatch.setattr(throughput_module, "credits_endpoint_prices", lambda *_: (1, 1))
    ranks = {"best": 0, "ranked": 9, "unranked": 10}
    monkeypatch.setattr(provider_ranking, "measured_provider_rank", lambda provider, _: ranks.get(provider, 1_000))
    # Reviewed routes and popular models come before the all-host groups, so
    # a model with many hosts cannot crowd them out of the cap.
    expected = [
        ("pinned", "anchor"), ("best", "anchor"), ("best", "popular"),
        ("best", "all"), ("ranked", "all"), ("pinned", "all"),
        ("fast", "popular"), ("ranked", "popular"),
    ]
    for limit in (0, 1, 3, 5, 7, 72):
        assert throughput_module.throughput_hot_candidates(limit=limit) == expected[:limit]
    pool.update({provider: list(reversed(models)) for provider, models in pool.items()})
    assert throughput_module.throughput_hot_candidates() == expected
    # A speed host with no comparison model still gets its best single route.
    pool["fast"] = ["fast-only"]
    assert ("fast", "fast-only") in throughput_module.throughput_hot_candidates()
    pool.clear()
    assert throughput_module.throughput_hot_candidates() == []


def test_multi_route_rotation_exact_cycles_and_overlap() -> None:
    from collections import Counter

    from trusted_router.synthetic.throughput import choose_throughput_targets

    hot = [("hot", str(i)) for i in range(7)]
    full = [("full", str(i)) for i in range(5)]
    counts: Counter[tuple[str, str]] = Counter()
    for slot in range(35):
        picks = choose_throughput_targets(full, hot_candidates=hot, routes_per_run=4, hot_per_run=3, now_epoch_seconds=slot * 300, interval_seconds=300)
        assert picks[:3] == [hot[(slot * 3 + j) % 7] for j in range(3)]
        assert picks[3:] == [full[slot % 5]]
        assert len(picks) == len(set(picks)) == 4
        counts.update(picks)
    assert {counts[route] for route in hot} == {15}
    assert {counts[route] for route in full} == {7}
    for slot in range(10):
        picks = choose_throughput_targets(hot, hot_candidates=hot, routes_per_run=4, hot_per_run=3, now_epoch_seconds=slot * 300, interval_seconds=300)
        expected = [hot[(slot * 3 + j) % 7] for j in range(3)] + [hot[slot % 7]]
        assert picks == list(dict.fromkeys(expected))
        assert choose_throughput_targets(full, now_epoch_seconds=slot * 300, interval_seconds=300) == [choose_throughput_target(full, now_epoch_seconds=slot * 300, interval_seconds=300)]
    assert choose_throughput_targets([], hot_candidates=[], routes_per_run=4, hot_per_run=3) == []
    assert choose_throughput_targets(full, routes_per_run=4, hot_per_run=3, now_epoch_seconds=0) == full[:4]
    assert choose_throughput_targets([], hot_candidates=hot, routes_per_run=4, hot_per_run=3, now_epoch_seconds=0) == hot[:4]
    assert choose_throughput_targets(hot[:1], hot_candidates=hot[:1], routes_per_run=4, hot_per_run=3) == hot[:1]
    with pytest.raises(ValueError, match="interval_seconds"):
        choose_throughput_targets(full, interval_seconds=0)
    with pytest.raises(ValueError, match="routes_per_run"):
        choose_throughput_targets(full, routes_per_run=1, hot_per_run=3)


def test_schedule_cost_conservatively_prices_both_tiers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(throughput_module, "credits_endpoint_prices", lambda *_: (1_000_000, 3_000_000))
    # Identical tiers still budget six probes (the deployed 5 hot + 1 full); runtime can only spend less.
    routes = [("fixture", "model")]
    assert throughput_module.projected_monthly_schedule_cost_microdollars(routes, routes) == 1_600 * 8_640 * 6
    assert throughput_module.projected_monthly_schedule_cost_microdollars(routes, []) == 1_600 * 8_640 * 6


def test_concurrent_throughput_failure_preserves_other_samples(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = [("fixture", str(i)) for i in range(4)]
    monkeypatch.setattr(cli_module, "choose_throughput_targets", lambda *_args, **_kwargs: routes)
    monkeypatch.setattr(cli_module, "throughput_candidates", lambda **_: routes)
    monkeypatch.setattr(cli_module, "throughput_hot_candidates", lambda: routes)

    async def scenario() -> tuple[list[ProviderBenchmarkSample], list[BaseException], float]:
        loop = asyncio.get_running_loop()
        started: set[str] = set()
        all_started = asyncio.Event()

        async def probe(_client: Any, _target: Any, **kwargs: Any) -> ProviderBenchmarkSample:
            model = kwargs["model"]
            started.add(model)
            if len(started) == 4:
                all_started.set()
            await asyncio.wait_for(all_started.wait(), timeout=2.0)
            if model == "0":
                raise RuntimeError("fixture failure")
            from dataclasses import replace
            return replace(_benchmark_sample(), model=model, status="error" if model == "1" else "success")

        monkeypatch.setattr(cli_module, "provider_throughput_probe", probe)
        errors: list[BaseException] = []
        began = loop.time()
        samples = await cli_module._throughput_pass(
            settings=Settings(environment="test", sentry_dsn=None), monitor_region="us-central1",
            api_key="fixture", route_limit=200, max_tokens=512,
            timeout_seconds=90, timeout_ceiling_seconds=210, interval_seconds=300,
            routes_per_run=4, hot_per_run=3, errors=errors,
        )
        return samples, errors, loop.time() - began

    samples, errors, took = asyncio.run(scenario(), loop_factory=FakeTimeLoop)
    assert took == 0
    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    assert [sample.model for sample in samples] == ["1", "2", "3"]
    assert [sample.status for sample in samples] == ["error", "success", "success"]


@pytest.mark.parametrize("throughput_only", [True, False])
@pytest.mark.parametrize("failure_count", [0, 1, 4])
def test_throughput_cli_ingests_siblings_before_failing(
    monkeypatch: pytest.MonkeyPatch, throughput_only: bool, failure_count: int,
) -> None:
    from dataclasses import replace

    routes = [("fixture", str(i)) for i in range(4)]
    posts: list[dict[str, Any]] = []

    async def probe(_client: Any, _target: Any, **kwargs: Any) -> ProviderBenchmarkSample:
        if int(kwargs["model"]) < failure_count:
            raise ValueError("fixture failure")
        return replace(_benchmark_sample(), model=kwargs["model"])

    async def empty_health(**_kwargs: Any) -> list[Any]:
        return []

    async def stream_probe(*_args: Any, **_kwargs: Any) -> str:
        return "fixture"

    async def route_health(*_args: Any, **_kwargs: Any) -> None:
        pass

    def ingest(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/internal/synthetic/benchmark"
        posts.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"recorded": 4 - failure_count}})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(cli_module.httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(ingest), **kwargs,
    ))
    monkeypatch.setattr(cli_module, "get_settings", lambda: Settings(
        environment="test", sentry_dsn=None,
        observer_internal_token="fixture", synthetic_monitor_api_key="fixture",  # noqa: S106 - test placeholders.
    ))
    monkeypatch.setattr(cli_module, "choose_throughput_targets", lambda *_args, **_kwargs: routes)
    monkeypatch.setattr(cli_module, "throughput_candidates", lambda **_: routes)
    monkeypatch.setattr(cli_module, "throughput_hot_candidates", lambda: routes)
    monkeypatch.setattr(cli_module, "provider_throughput_probe", probe)
    monkeypatch.setattr(cli_module, "_one_probe_pass", empty_health)
    monkeypatch.setattr(cli_module, "streaming_chat_completion_probe", stream_probe)
    monkeypatch.setattr(cli_module, "_post_route_health_if_due", route_health)
    monkeypatch.setenv("TR_SYNTHETIC_MONITOR_REGION", "us-central1")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_REGION", "us-central1")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_ENABLED", "true")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_ONLY", str(throughput_only).lower())
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_ROUTES_PER_RUN", "4")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_HOT_PER_RUN", "3")
    monkeypatch.setenv("TR_SYNTHETIC_ROTATION_ENABLED", "false")
    monkeypatch.setenv("TR_SYNTHETIC_RUNS_PER_INVOCATION", "1")
    monkeypatch.delenv("TR_SYNTHETIC_REMEDIATOR_URL", raising=False)

    assert cli_module.main([]) == (1 if failure_count else 0)
    if failure_count == 4:
        assert posts == []
    else:
        assert len(posts) == 1
        assert {sample["model"] for sample in posts[0]["samples"]} == {
            str(i) for i in range(failure_count, 4)
        }


def test_single_route_cli_invalid_token_configuration_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_module, "get_settings", lambda: Settings(
        environment="test", sentry_dsn=None,
        observer_internal_token="fixture", synthetic_monitor_api_key="fixture",  # noqa: S106 - test placeholders.
    ))
    monkeypatch.setattr(cli_module, "throughput_candidates", lambda **_: [("fixture", "model")])
    monkeypatch.setenv("TR_SYNTHETIC_MONITOR_REGION", "us-central1")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_REGION", "us-central1")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_ENABLED", "true")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_ONLY", "true")
    monkeypatch.setenv("TR_SYNTHETIC_THROUGHPUT_MAX_TOKENS", "0")
    monkeypatch.delenv("TR_SYNTHETIC_THROUGHPUT_ROUTES_PER_RUN", raising=False)
    monkeypatch.delenv("TR_SYNTHETIC_THROUGHPUT_HOT_PER_RUN", raising=False)

    assert cli_module.main([]) == 1
