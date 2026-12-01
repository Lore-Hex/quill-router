from dataclasses import replace

import pytest

from trusted_router.catalog import MODELS
from trusted_router.dashboard import _comparison_summary, _model_comparison_faq_items, _seo_comparison_description


@pytest.mark.parametrize(("left_limit", "right_limit"), [(120_000, 250_000), (120_000, 120_000), (0, 250_000), (120_000, 0)])
def test_comparison_description_uses_current_context_limits(left_limit: int, right_limit: int) -> None:
    base = MODELS["z-ai/glm-5.3"]
    left = replace(base, id="qwen/qwen3.5-122b-a10b", context_length=left_limit)
    right = replace(base, id="tencent/hy4-preview", context_length=right_limit)
    description = _seo_comparison_description(left, right, "")
    assert "TrustedRouter" in description
    assert "Qwen3.5-122B-A10B" in description and "Tencent Hy4 Preview" in description
    if left_limit and right_limit:
        assert f"{left_limit:,}" in description and f"{right_limit:,}" in description
        assert ("both have" in description) == (left_limit == right_limit)
    else:
        assert "context window" not in description
    assert len(description) <= 160


def test_summary_groups_all_advantages_under_one_model_name() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=200_000)
    right = replace(left, name="Beta", context_length=100_000)
    summary = _comparison_summary(
        left, right, left_total=100, right_total=200, left_routes=3, right_routes=2,
        left_measured=100, right_measured=200,
    )
    assert summary.count("Alpha") == 1
    assert "lower listed price for a 50/50 mix of input and output tokens" in summary
    assert "more routes available with Credits" in summary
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
    assert "Alpha has the larger context window and the shorter median time to first token on its fastest sampled route." in summary
    assert "Beta has the lower listed price for a 50/50 mix of input and output tokens and more routes available with Credits." in summary


def test_summary_reports_ties_without_declaring_a_winner() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=100_000)
    right = replace(left, name="Beta")
    summary = _comparison_summary(
        left, right, left_total=100, right_total=100, left_routes=2, right_routes=2,
        left_measured=100, right_measured=100,
    )
    assert "Alpha has" not in summary and "Beta has" not in summary
    assert "both models cost the same" in summary
    assert "Each model has 2 routes available with Credits" in summary
    assert "context windows are the same size" in summary
    assert "same median time to first token" in summary


def test_summary_does_not_treat_missing_prices_or_probes_as_winners() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=0)
    right = replace(left, name="Beta", context_length=100_000)
    summary = _comparison_summary(
        left, right, left_total=0, right_total=100, left_routes=0, right_routes=2,
        left_measured=None, right_measured=200,
    )
    assert "pricing for your chosen provider route" in summary
    assert "time" not in summary.lower()
    assert "lower" not in summary
    assert "larger context window" not in summary


@pytest.mark.parametrize(
    ("left_id", "right_id", "guidance"),
    [
        ("google/gemma-4-31b-it", "openai/gpt-oss-120b", "which tests pass"),
        ("openai/gpt-oss-120b", "qwen/qwen3.8-27b", "actual token mix"),
        (
            "deepseek/deepseek-v4-flash",
            "nvidia/nemotron-3-ultra-550b-a55b",
            "charges for output tokens",
        ),
    ],
)
def test_selected_comparison_guidance_preserves_missing_evidence_and_pair_order(
    left_id: str, right_id: str, guidance: str,
) -> None:
    base = MODELS["z-ai/glm-5.3"]
    for first, second in ((left_id, right_id), (right_id, left_id)):
        summary = _comparison_summary(
            replace(base, id=first, name="Alpha"),
            replace(base, id=second, name="Beta"),
            left_total=0, right_total=0, left_routes=0, right_routes=0,
            left_measured=None, right_measured=None,
        )
        assert guidance in summary
        assert "pricing for your chosen provider route" in summary
        assert "Alpha has" not in summary and "Beta has" not in summary


@pytest.mark.parametrize("timings", [(120, None), (None, 120)])
def test_partial_comparison_faq_shows_only_the_observed_timing(timings: tuple[int | None, int | None]) -> None:
    base = MODELS["z-ai/glm-5.3"]
    models = (replace(base, name="Alpha"), replace(base, name="Beta"))
    answers = dict(_model_comparison_faq_items(*models, comparison={
        "summary": "", "left_price": None, "right_price": "$2.00",
        "evidence": tuple({"fastest_ttft_ms": ms} for ms in timings),
    }))
    price = answers["Is Alpha or Beta cheaper?"]
    assert "one million input tokens plus one million output tokens" in price
    assert "$2.00 for Beta" in price and "Alpha" not in price
    measured = models[timings.index(120)].name
    unmeasured = models[timings.index(None)].name
    assert "Is Alpha or Beta faster?" not in answers
    speed = answers[f"What is the measured time to first token for {measured}?"]
    assert measured in speed and "120 ms" in speed
    assert unmeasured not in speed
