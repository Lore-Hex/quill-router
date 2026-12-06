"""Comparison page copy: summary sentence, search snippet and FAQ answers.

The models are built here rather than read from the live catalog, so a model
being retired never breaks these tests.
"""

import pytest

from trusted_router.catalog import Model
from trusted_router.dashboard import (
    _comparison_summary_sentences,
    _model_comparison_faq_items,
    _seo_comparison_description,
)


def _model(model_id: str, name: str, context_length: int = 100_000) -> Model:
    return Model(id=model_id, name=name, provider=model_id.split("/")[0], context_length=context_length)


ALPHA = _model("test/alpha", "Alpha", 200_000)
BETA = _model("test/beta", "Beta", 100_000)
# A featured pair (its search snippet gives both prices and both context windows).
ULTRA = _model("nvidia/nemotron-3-ultra-550b-a55b", "NVIDIA: Nemotron 3 Ultra", 262_144)
LIGHTNING = _model("nvidia/nemotron-3.5-lightning", "NVIDIA: Nemotron 3.5 Lightning", 262_144)


def _summary(left: Model, right: Model, **kwargs: object) -> str:
    values: dict[str, object] = {
        "left_total": 100, "right_total": 200, "left_routes": 2, "right_routes": 2,
        "left_measured": None, "right_measured": None,
    }
    values.update(kwargs)
    return " ".join(_comparison_summary_sentences(left, right, **values))  # type: ignore[arg-type]


def test_summary_groups_each_models_advantages_in_one_sentence() -> None:
    summary = _summary(ALPHA, BETA, left_routes=3, left_measured=100, right_measured=200)
    assert summary.count("Alpha") == 1 and "Beta has" not in summary
    for advantage in (
        "lower price per 1M input + 1M output tokens",
        "more providers to fall back on",
        "larger context window",
        "shorter median time to first token",
    ):
        assert advantage in summary


def test_summary_reports_ties_and_ignores_missing_evidence() -> None:
    tie = _summary(ALPHA, _model("test/beta", "Beta", 200_000), right_total=100, left_measured=100, right_measured=100)
    assert "Alpha has" not in tie and "Beta has" not in tie
    assert "Both models cost the same" in tie and "same median time to first token" in tie
    assert "Each model is served by two providers, so requests can fall back" in tie
    # Every tie note names its noun, so it reads alone in a snippet.
    assert "Both models have a 200,000-token context window." in tie

    # No price, no context and no timing for Alpha: none of those can make Beta a winner.
    missing = _summary(_model("test/alpha", "Alpha", 0), BETA, left_total=0, left_routes=0, right_measured=200)
    assert missing == "Beta has more providers to fall back on."

    # One provider against none is not a fallback.
    single = _summary(_model("test/alpha", "Alpha", 0), BETA, left_total=0, left_routes=0, right_routes=1)
    assert single == "Beta has a route you can pay for with TrustedRouter credits."


@pytest.mark.parametrize("prices", [("$2.80", "$0.23"), (None, "$0.23")])
def test_featured_snippet_pairs_each_price_with_its_model(prices: tuple[str | None, str]) -> None:
    description = _seo_comparison_description(
        ULTRA, LIGHTNING, {"left_price": prices[0], "right_price": prices[1]},
    )
    assert description.count("NVIDIA") == 1  # the shared publisher is named once
    assert "Context: both fit 262K tokens." in description or "context: both fit 262K tokens." in description
    if prices[0]:
        assert description.startswith(
            "1M in + 1M out: NVIDIA Nemotron 3 Ultra from $2.80, Nemotron 3.5 Lightning from $0.23."
        )
    else:
        assert "$" not in description  # one price alone would read as a comparison
    assert "speed" not in description.lower() and len(description) <= 160


@pytest.mark.parametrize(
    ("sentences", "expected_start"),
    [
        # Too long: the first sentence is kept whole instead of being cut with "...".
        (
            (
                "Alpha has more providers to fall back on and the larger context window (1,048,576 vs 262,144 tokens).",
                "Beta has the lower price per 1M input + 1M output tokens.",
            ),
            "Alpha has more providers to fall back on and the larger context window (1,048,576 vs 262,144 tokens). Compare",
        ),
        # Too short: both models are named.
        (
            ("Each model is served by one provider.",),
            "Each model is served by one provider. Compare price, context, and privacy for Alpha and Beta",
        ),
    ],
)
def test_other_snippets_stay_whole_and_within_length(sentences: tuple[str, ...], expected_start: str) -> None:
    # Summaries comparing prices come from pairs whose table has a price row.
    description = _seo_comparison_description(ALPHA, BETA, {"summary_sentences": sentences, "shows_price": True})
    assert description.startswith(expected_start)
    assert description.endswith(".") and len(description) <= 160


def test_faq_keeps_the_publisher_and_answers_only_what_was_measured() -> None:
    answers = dict(_model_comparison_faq_items(ULTRA, LIGHTNING, comparison={
        "summary_sentences": (), "left_price": None, "right_price": "$0.23",
        "evidence": ({"fastest_ttft_ms": 120}, {"fastest_ttft_ms": None}),
    }))
    # One price: no "which is cheaper" question.
    assert not any("cheaper" in question for question in answers)
    price = answers["How much does NVIDIA Nemotron 3.5 Lightning cost on TrustedRouter?"]
    assert "1M input + 1M output tokens" in price and "$0.23" in price
    # One timing: no "which is faster" question, and the unmeasured model is not mentioned.
    assert not any("faster" in question for question in answers)
    speed = answers["What is the measured time to first token for NVIDIA Nemotron 3 Ultra?"]
    assert "120 ms" in speed and "Lightning" not in speed
    # No summary: no "Which should I use" question.
    assert not any(question.startswith("Which should I use") for question in answers)


def test_faq_answers_which_to_use_with_the_whole_summary() -> None:
    sentences = _comparison_summary_sentences(
        ALPHA, BETA, left_total=100, right_total=200, left_routes=3, right_routes=1,
        left_measured=200, right_measured=100,
    )
    assert len(sentences) == 2
    answers = dict(_model_comparison_faq_items(ALPHA, BETA, comparison={
        "summary_sentences": sentences, "left_price": None, "right_price": None,
        "evidence": ({"fastest_ttft_ms": None}, {"fastest_ttft_ms": None}),
    }))
    assert answers["Which should I use, Alpha or Beta?"] == " ".join(sentences)
