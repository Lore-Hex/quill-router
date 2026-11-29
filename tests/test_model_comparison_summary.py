from dataclasses import replace

import pytest

from trusted_router.catalog import MODELS
from trusted_router.dashboard import _comparison_summary


def test_summary_groups_all_advantages_under_one_model_name() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=200_000)
    right = replace(left, name="Beta", context_length=100_000)
    summary = _comparison_summary(
        left, right, left_total=100, right_total=200, left_routes=3, right_routes=2,
        left_measured=100, right_measured=200,
    )
    assert summary.count("Alpha") == 1
    assert "lower published input-plus-output rate" in summary
    assert "more Credits provider routes" in summary
    assert "larger context window" in summary
    assert "lower measured p50 time to first token" in summary
    assert "Beta has" not in summary


def test_summary_keeps_price_and_speed_winners_separate() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=200_000)
    right = replace(left, name="Beta", context_length=100_000)
    summary = _comparison_summary(
        left, right, left_total=200, right_total=100, left_routes=2, right_routes=3,
        left_measured=100, right_measured=200,
    )
    assert "Alpha has the larger context window and the lower measured p50 time to first token." in summary
    assert "Beta has the lower published input-plus-output rate and more Credits provider routes." in summary


def test_summary_reports_ties_without_declaring_a_winner() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=100_000)
    right = replace(left, name="Beta")
    summary = _comparison_summary(
        left, right, left_total=100, right_total=100, left_routes=2, right_routes=2,
        left_measured=100, right_measured=100,
    )
    assert "Alpha has" not in summary and "Beta has" not in summary
    assert "rates are equal" in summary
    assert "Both have 2 Credits provider routes" in summary
    assert "context windows are the same size" in summary
    assert "equal p50 time to first token" in summary


def test_summary_does_not_treat_missing_prices_or_probes_as_winners() -> None:
    left = replace(MODELS["z-ai/glm-5.3"], name="Alpha", context_length=0)
    right = replace(left, name="Beta", context_length=100_000)
    summary = _comparison_summary(
        left, right, left_total=0, right_total=100, left_routes=0, right_routes=2,
        left_measured=None, right_measured=200,
    )
    assert "price comparison is not available" in summary
    assert "not enough recent probe data" in summary
    assert "lower" not in summary
    assert "larger context window" not in summary


@pytest.mark.parametrize(
    ("left_id", "right_id", "guidance"),
    [
        ("google/gemma-4-31b-it", "openai/gpt-oss-120b", "tool-call reliability"),
        ("openai/gpt-oss-120b", "qwen/qwen3.8-27b", "actual token mix"),
        (
            "deepseek/deepseek-v4-flash",
            "nvidia/nemotron-3-ultra-550b-a55b",
            "fastest provider and cheapest provider may differ",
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
        assert "price comparison is not available" in summary
        assert "not enough recent probe data" in summary
        assert "Alpha has" not in summary and "Beta has" not in summary
