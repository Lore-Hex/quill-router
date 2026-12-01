from dataclasses import replace

import pytest

from trusted_router.catalog import MODELS
from trusted_router.dashboard import (
    _comparison_summary,
    _model_comparison_faq_items,
    _seo_comparison_description,
)


@pytest.mark.parametrize(("left_limit", "right_limit"), [(120_000, 250_000), (120_000, 120_000), (0, 250_000), (120_000, 0)])
def test_comparison_description_uses_current_context_limits(left_limit: int, right_limit: int) -> None:
    left = replace(MODELS["qwen/qwen3.5-122b-a10b"], context_length=left_limit)
    right = replace(MODELS["tencent/hy4-preview"], context_length=right_limit)
    description = _seo_comparison_description(left, right, {"summary": ""})
    assert "TrustedRouter" in description
    assert "Qwen3.5-122B-A10B" in description and "Tencent Hy4 Preview" in description
    if left_limit and right_limit:
        assert "Qwen3.5-122B-A10B vs Tencent Hy4 Preview context:" in description
        assert ("both fit 120K" in description) == (left_limit == right_limit)
        assert "120K" in description and f"{right_limit // 1000}K" in description
    else:
        assert "context" not in description
    assert len(description) <= 160


@pytest.mark.parametrize(("left_price", "right_price"), [("$2.47", "$3.52"), (None, "$3.52")])
def test_context_description_gives_both_prices_only_when_both_are_listed(
    left_price: str | None, right_price: str,
) -> None:
    left = replace(MODELS["qwen/qwen3.5-122b-a10b"], context_length=500_000)
    right = replace(MODELS["tencent/hy4-preview"], context_length=250_000)
    description = _seo_comparison_description(left, right, {"left_price": left_price, "right_price": right_price})
    assert "500K vs 250K tokens." in description
    if left_price:
        assert description.startswith("1M in + 1M out: Qwen3.5-122B-A10B from $2.47, Tencent Hy4 Preview from $3.52.")
    else:
        assert "$" not in description
    assert len(description) <= 160


def test_equal_context_description_pairs_each_starting_price_with_its_model() -> None:
    left = replace(MODELS["deepseek/deepseek-v4.1-flash"], context_length=250_000)
    right = replace(MODELS["nvidia/nemotron-3.5-super-vl"], context_length=250_000)
    description = _seo_comparison_description(left, right, {"left_price": "$1.30", "right_price": "$0.72"})
    assert "Context: both fit 250K tokens." in description
    assert "1M in + 1M out: DeepSeek V4.1 Flash from $1.30, NVIDIA Nemotron 3.5 Super VL from $0.72." in description
    assert "TrustedRouter" in description and len(description) <= 160


def test_summary_groups_all_advantages_under_one_model_name() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=200_000)
    right = replace(left, name="Beta", context_length=100_000)
    summary = _comparison_summary(
        left, right, left_total=100, right_total=200, left_routes=3, right_routes=2,
        left_measured=100, right_measured=200,
    )
    assert summary.count("Alpha") == 1
    assert "lower price per 1M input + 1M output tokens" in summary
    assert "more providers to fall back on" in summary
    assert "larger context window" in summary
    assert "shorter median time to first token on its fastest sampled route" in summary
    assert "Beta has" not in summary


def test_summary_keeps_price_and_speed_winners_separate() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=200_000)
    right = replace(left, name="Beta", context_length=100_000)
    summary = _comparison_summary(
        left, right, left_total=200, right_total=100, left_routes=2, right_routes=3,
        left_measured=100, right_measured=200,
    )
    assert "Alpha has the larger context window (200,000 vs 100,000 tokens) and the shorter median time to first token on its fastest sampled route." in summary
    assert "Beta has the lower price per 1M input + 1M output tokens and more providers to fall back on." in summary


def test_summary_reports_ties_without_declaring_a_winner() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=100_000)
    right = replace(left, name="Beta")
    summary = _comparison_summary(
        left, right, left_total=100, right_total=100, left_routes=2, right_routes=2,
        left_measured=100, right_measured=100,
    )
    assert "Alpha has" not in summary and "Beta has" not in summary
    assert "Both models cost the same" in summary
    assert "Each model is served by two providers, so requests can fall back" in summary
    assert "Both have a 100,000-token context window." in summary
    assert "same median time to first token" in summary


def test_summary_does_not_treat_missing_prices_or_probes_as_winners() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=0)
    right = replace(left, name="Beta", context_length=100_000)
    summary = _comparison_summary(
        left, right, left_total=0, right_total=100, left_routes=0, right_routes=2,
        left_measured=None, right_measured=200,
    )
    assert "Beta has more providers to fall back on." in summary
    assert "time" not in summary.lower()
    assert "lower" not in summary
    assert "larger context window" not in summary


def test_single_route_against_none_does_not_promise_fallback() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=0)
    right = replace(left, name="Beta")
    summary = _comparison_summary(
        left, right, left_total=0, right_total=100, left_routes=0, right_routes=1,
        left_measured=None, right_measured=None,
    )
    assert summary == "Beta has a route you can pay for with TrustedRouter credits."


def test_featured_description_never_promises_unmeasured_speed() -> None:
    left = MODELS["qwen/qwen3.8-27b"]
    right = MODELS["thinkingmachines/inkling"]
    description = _seo_comparison_description(left, right, {"left_price": "$0.39", "right_price": "$5.33"})
    assert description.startswith("1M in + 1M out: Qwen3.8 27B from $0.39, Thinking Machines Inkling from $5.33.")
    assert "Context:" in description and "Try both with one TrustedRouter key." in description
    assert "speed" not in description.lower() and len(description) <= 160


@pytest.mark.parametrize("prices", [("$2.80", "$0.23"), ("$1.25", "$1.40"), (None, "$0.23")])
def test_nemotron_search_description_uses_catalog_prices(prices: tuple[str | None, str]) -> None:
    left = MODELS["nvidia/nemotron-3-ultra-550b-a55b"]
    right = MODELS["nvidia/nemotron-3.5-lightning"]
    description = _seo_comparison_description(left, right, {"left_price": prices[0], "right_price": prices[1]})
    assert "NVIDIA Nemotron 3 Ultra" in description and "Nemotron 3.5 Lightning" in description
    assert description.count("NVIDIA") == 1
    assert "TrustedRouter" in description and len(description) <= 160
    if prices[0] is None:
        assert "$" not in description
    else:
        assert f"NVIDIA Nemotron 3 Ultra from {prices[0]}" in description
        assert f"Nemotron 3.5 Lightning from {prices[1]}" in description
        assert "1M in + 1M out" in description


def test_nemotron_publisher_survives_in_both_comparison_faq_answers() -> None:
    left = MODELS["nvidia/nemotron-3-ultra-550b-a55b"]
    right = MODELS["nvidia/nemotron-3.5-lightning"]
    summary = _comparison_summary(
        left, right, left_total=200, right_total=100, left_routes=4, right_routes=2,
        left_measured=None, right_measured=None,
    )
    items = _model_comparison_faq_items(left, right, comparison={
        "summary": summary, "left_price": "$2.00", "right_price": "$1.00",
        "evidence": ({"fastest_ttft_ms": None},) * 2,
    })
    for _, answer in items[:2]:
        assert "NVIDIA Nemotron 3 Ultra" in answer and "NVIDIA Nemotron 3.5 Lightning" in answer


def test_comparison_without_a_price_or_verdict_keeps_the_api_answer() -> None:
    base = MODELS["z-ai/glm-5.3"]
    answers = _model_comparison_faq_items(replace(base, name="Alpha"), replace(base, name="Beta"), comparison={
        "summary": "", "left_price": None, "right_price": None, "evidence": ({"fastest_ttft_ms": None},) * 2,
    })
    assert [question for question, _ in answers] == ["Can I test Alpha and Beta with the same API?"]


@pytest.mark.parametrize("timings", [(120, None), (None, 120)])
def test_partial_comparison_faq_shows_only_the_observed_timing(timings: tuple[int | None, int | None]) -> None:
    base = MODELS["z-ai/glm-5.3"]
    models = (replace(base, name="Alpha"), replace(base, name="Beta"))
    answers = dict(_model_comparison_faq_items(*models, comparison={
        "summary": "", "left_price": None, "right_price": "$2.00",
        "evidence": tuple({"fastest_ttft_ms": ms} for ms in timings),
    }))
    assert "Is Alpha or Beta cheaper?" not in answers
    price = answers["How much does Beta cost on TrustedRouter?"]
    assert "1M input + 1M output tokens" in price
    assert "$2.00 for Beta" in price and "Alpha" not in price
    measured = models[timings.index(120)].name
    unmeasured = models[timings.index(None)].name
    assert "Is Alpha or Beta faster?" not in answers
    speed = answers[f"What is the measured time to first token for {measured}?"]
    assert measured in speed and "120 ms" in speed
    assert unmeasured not in speed
