"""Search snippets built from catalog data stay in the sitemap's range for any data.

The 2026-12-05 hourly price refresh repriced BytePlus, so the provider page's
snippet, which quotes the first priced catalog row, fell to 112 characters. The
sitemap hygiene test (120 to 160 characters) failed the snapshot, provider
quarantine froze BytePlus prices and the refresh lost an hour. A cosmetic string
must never block a price publish, so every builder that puts catalog or refresh
data in a description goes through `fit_seo_description`, and these tests drive
each one with adversarial values instead of today's catalog.
"""

from __future__ import annotations

import re
import string
from collections.abc import Callable
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import cast

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from tests.fixture_routes import bypass_catalog_caches, drop_routes, serve_on_fixture_route
from tests.rerank_manifest_fixtures import install_public_rerank_models
from tests.test_sitemap_seo_hygiene import _SeoParser
from trusted_router import dashboard
from trusted_router.catalog import Model, is_publicly_listed
from trusted_router.fortanix_launch import LaunchOfferFacts
from trusted_router.seo_meta import (
    SEO_DESCRIPTION_MAX_LENGTH,
    SEO_DESCRIPTION_MIN_LENGTH,
    SEO_TITLE_MAX_LENGTH,
    fit_seo_description,
    seo_title,
    truncate_seo_text,
)

LOW, HIGH = SEO_DESCRIPTION_MIN_LENGTH, SEO_DESCRIPTION_MAX_LENGTH
SLACK = HIGH - LOW

SPACED_80 = "Extraordinarily Long Experimental Mixture of Experts Instruct Preview Model 2026"
assert len(SPACED_80) == 80
NAMES = (
    "",
    "X",
    "GLM 5.3",
    "DeepSeek V4.1 Flash 1017 Ultra-fast on Fireworks",
    SPACED_80,
    "A" * 80,  # one 80-character token: no word boundary to cut on
)
# Names a real catalog row could carry: the snippet must read whole for these.
NORMAL_NAMES = ("X", "glm-5-4", "dola-seed-2-1-turbo", "DeepSeek V4.1 Flash 1017 Ultra-fast on Fireworks")
PRICES = ("$0/1M", "$1.477/1M", "$0.5275/1M to $2.6375/1M", "$123,456.789/1M to $987,654.321/1M")
NORMAL_PRICES = PRICES[:3]

_catalog_text = st.text(alphabet=string.ascii_letters + string.digits + " -./$,:()&'", max_size=120)
_property = hypothesis_settings(max_examples=150, deadline=None)


def assert_in_range(text: str) -> None:
    assert LOW <= len(text) <= HIGH, (len(text), text)


def assert_whole(text: str) -> None:
    """In range, a finished sentence, and never cut with "..."."""
    assert_in_range(text)
    assert text.endswith(".") and not text.endswith("..."), text


def assert_no_space_before_punctuation(text: str) -> None:
    """A name with a trailing space must not leave " .", " ," or " :" behind it.

    The snippet collapses runs of whitespace but keeps one space, so a name
    published as "UI-TARS 7B " would read "UI-TARS 7B ." unless the builder
    collapses the name itself before formatting.
    """
    for mark in (" .", " ,", " :"):
        assert mark not in text, (mark, text)


def test_bounds_match_the_sitemap_hygiene_rule() -> None:
    assert (LOW, HIGH, SEO_TITLE_MAX_LENGTH) == (120, 160, 60)


# --- the helper ----------------------------------------------------------------

IN_RANGE_CORE = (
    "Compare every TrustedRouter route for Hermes 4 405B, including token pricing, "
    "context limits, privacy policy, and its regional availability."
)
assert LOW <= len(IN_RANGE_CORE) <= HIGH


def test_fit_returns_the_first_phrasing_in_range_unchanged() -> None:
    assert fit_seo_description(IN_RANGE_CORE, "Never appended.") == IN_RANGE_CORE
    too_long = IN_RANGE_CORE + " " + IN_RANGE_CORE
    assert fit_seo_description((too_long, IN_RANGE_CORE, "Short.")) == IN_RANGE_CORE
    # Whitespace from multi-line literals is normalized, as the template does.
    assert fit_seo_description(IN_RANGE_CORE.replace(" ", "  \n")) == IN_RANGE_CORE


def test_fit_appends_tails_in_order_only_while_short() -> None:
    core = "BytePlus ModelArk pricing: glm-5-4 costs $1.477/1M input and $4.642/1M output tokens."
    tails = ("Compare model rates below.", "Each row links to its model page.", "Never needed.")
    assert fit_seo_description(core, *tails) == f"{core} {tails[0]} {tails[1]}"


def test_fit_skips_a_tail_that_would_overflow_and_uses_a_later_one() -> None:
    core = (
        "Review independent benchmark scores and TrustedRouter route measurements for "
        "Claude Opus 4.8, with cited sources."
    )
    assert len(core) == 113
    result = fit_seo_description(core, "This tail sentence is much too long to fit in the room left.", "It fits.")
    assert result == f"{core} It fits."


def test_fit_pads_the_longest_phrasing_that_fits_when_none_is_in_range() -> None:
    middle = "This phrasing fits but is short of the minimum."
    tails = ("The first tail is a sentence.", "The second tail is one too.", "The third tail is as well.")
    result = fit_seo_description(("Word " * 40, middle, "Short."), *tails)
    assert result == " ".join((middle, *tails))
    assert_in_range(result)


def test_fit_cuts_on_a_word_boundary_only_when_every_phrasing_is_too_long() -> None:
    words = " ".join(f"word{index}" for index in range(60))
    result = fit_seo_description((words + " extra", words))
    assert_in_range(result)
    assert result.endswith("...")
    kept = result.removesuffix("...")
    assert words.startswith(kept) and words[len(kept)] == " "


def test_fit_uses_the_fallback_instead_of_a_cut() -> None:
    words = " ".join(f"word{index}" for index in range(60))
    tails = ("The first tail is a sentence.", "The second tail is one too.", "The third tail is as well.")
    # Every phrasing is too long: the fallback is fitted the same way, with the tails.
    fallback = ("Fallback lead that is itself too long. " * 5, "A short fallback.")
    assert fit_seo_description((words,), *tails, fallback=fallback) == " ".join(("A short fallback.", *tails))
    assert fit_seo_description((words,), fallback=IN_RANGE_CORE) == IN_RANGE_CORE
    # A phrasing that fits, even one needing tails, wins over the fallback.
    assert fit_seo_description((words, "Fits."), *tails, fallback=IN_RANGE_CORE) == " ".join(("Fits.", *tails))
    assert fit_seo_description(IN_RANGE_CORE, fallback="Never used.") == IN_RANGE_CORE


def test_fit_cuts_inside_one_long_token_rather_than_fall_short() -> None:
    assert_in_range(fit_seo_description("A" * 300))
    assert_in_range(fit_seo_description("Short lead. " + "B" * 300))
    # A tail longer than the slack that cannot fit is cut rather than dropped short.
    assert_in_range(fit_seo_description("C" * 100, "D" * 90))


def test_fit_needs_a_core_phrasing() -> None:
    with pytest.raises(ValueError):
        fit_seo_description(())


def test_truncate_min_length_cuts_inside_a_word_only_when_needed() -> None:
    text = "Short " + "B" * 200
    assert truncate_seo_text(text, HIGH) == "Short..."  # unchanged default
    assert_in_range(truncate_seo_text(text, HIGH, min_length=LOW))
    sentence = " ".join(["word"] * 60)
    assert truncate_seo_text(sentence, HIGH, min_length=LOW) == truncate_seo_text(sentence, HIGH)


CUT_PUNCTUATION = tuple(" ,:;|-.")


def test_truncate_never_puts_dots_after_a_period() -> None:
    # The word-boundary cut lands just after a sentence's period: "...." before.
    assert truncate_seo_text("x" * 150 + ". " + "y" * 20, HIGH) == "x" * 150 + "..."
    assert fit_seo_description("A" * 117 + ".", "B" * 50) == "A" * 117 + "..."
    # Titles too: a cut after "Inc." in a name.
    assert seo_title("A" * 50 + " Inc. Model Name Long") == "A" * 50 + " Inc..."


@pytest.mark.parametrize("mark", [",", "-", ":", ";", "|", "."])
def test_truncate_inside_a_word_drops_dangling_punctuation(mark: str) -> None:
    # A cut inside one long token that ends on punctuation: "a-..." before.
    text = "Short " + "a" * 150 + mark + "b" * 20
    assert truncate_seo_text(text, HIGH, min_length=LOW) == "Short " + "a" * 150 + "..."


def test_truncate_keeps_punctuation_when_dropping_it_would_fall_short() -> None:
    # Dropping a long run of punctuation would leave the text under min_length.
    text = "Short " + "a" * 80 + "-" * 100
    result = truncate_seo_text(text, HIGH, min_length=LOW)
    assert result == text[: HIGH - 3] + "..."
    assert_in_range(result)


@_property
@given(text=st.text(alphabet="ab .,:;|-", min_size=1, max_size=400))
def test_truncate_holds_the_range_and_cuts_cleanly_whenever_it_can(text: str) -> None:
    normalized = " ".join(text.split())
    result = truncate_seo_text(text, HIGH, min_length=LOW)
    if len(normalized) <= HIGH:
        assert result == normalized
        return
    assert_in_range(result)
    kept = result.removesuffix("...")
    assert normalized.startswith(kept)
    # Punctuation stays before "..." only when dropping it would fall short.
    assert not kept.endswith(CUT_PUNCTUATION) or len(kept.rstrip("".join(CUT_PUNCTUATION))) + 3 < LOW, result


_words = st.lists(st.text(alphabet="abcdefghij", min_size=1, max_size=14), max_size=30).map(" ".join)
_short_tail = st.text(alphabet="abcdefghij ", min_size=1, max_size=SLACK - 1).map(
    lambda text: (" ".join(text.split()) or "x") + "."
)


@_property
@given(core=_words, tails=st.lists(_short_tail, max_size=8))
def test_fit_holds_the_bound_whenever_callers_follow_its_rules(core: str, tails: list[str]) -> None:
    # The caller rules: every tail fits the slack, and core plus tails reach the minimum.
    filler = (f"Another accurate tail sentence {index}." for index in range(LOW))
    while len(" ".join(part for part in (" ".join(core.split()), *tails) if part)) < LOW:
        tails.append(next(filler))
    result = fit_seo_description(core, *tails)
    assert_in_range(result)
    if len(" ".join(core.split())) <= HIGH:
        assert not result.endswith("...")


# --- provider pages: /providers/{slug} and /providers/{slug}/performance --------


@pytest.mark.parametrize("provider_name", ["BytePlus ModelArk", "B", "", SPACED_80])
@pytest.mark.parametrize("model_name", NAMES)
def test_byteplus_pricing_snippet_is_in_range_for_any_row(provider_name: str, model_name: str) -> None:
    for prompt, completion in product(PRICES, PRICES):
        row = {"name": model_name, "prompt_price": prompt, "completion_price": completion}
        assert_in_range(dashboard._provider_description(provider_name, row))


@pytest.mark.parametrize("model_name", NORMAL_NAMES)
def test_byteplus_pricing_snippet_reads_whole_and_quotes_the_row(model_name: str) -> None:
    for prompt, completion in product(NORMAL_PRICES, NORMAL_PRICES):
        row = {"name": model_name, "prompt_price": prompt, "completion_price": completion}
        text = dashboard._provider_description("BytePlus ModelArk", row)
        assert_whole(text)
        assert text.startswith(
            f"BytePlus ModelArk pricing: {model_name} costs {prompt} input and {completion} output tokens."
        )


def test_byteplus_snippet_for_the_2026_12_05_refresh_row() -> None:
    row = {"name": "glm-5-4", "prompt_price": "$1.477/1M", "completion_price": "$4.642/1M"}
    legacy = (
        "BytePlus ModelArk pricing: glm-5-4 costs $1.477/1M input and $4.642/1M output tokens. "
        "Compare model rates below."
    )
    assert len(legacy) == 112  # what the snapshot rendered
    assert dashboard._provider_description("BytePlus ModelArk", row) == (
        f"{legacy} Each row links to its model page."
    )


@_property
@given(provider_name=_catalog_text, model_name=_catalog_text, prompt=_catalog_text, completion=_catalog_text)
def test_byteplus_pricing_snippet_property(provider_name: str, model_name: str, prompt: str, completion: str) -> None:
    row = {"name": model_name, "prompt_price": prompt, "completion_price": completion}
    assert_in_range(dashboard._provider_description(provider_name, row))


def test_provider_snippets_are_in_range_for_any_name_length() -> None:
    for length in range(201):
        name = " ".join(["Provider"] * 30)[:length].strip()
        for text in (dashboard._provider_description(name, None), dashboard._provider_performance_description(name)):
            assert_in_range(text)
            if len(name) <= 80:
                assert_whole(text)
                assert name in text


def test_provider_snippets_keep_todays_copy_for_short_names() -> None:
    assert dashboard._provider_description("Groq", None) == (
        "Explore Groq models on TrustedRouter with current routes, token pricing, policy sources, "
        "privacy posture, regional availability, and API support."
    )
    assert dashboard._provider_performance_description("Groq") == (
        "Review measured TTFT, effective throughput, uptime, and sampled model routes for Groq on "
        "TrustedRouter using metadata-only production probes."
    )


@pytest.mark.parametrize("name", NAMES)
def test_provider_snippets_hold_for_adversarial_names(name: str) -> None:
    assert_in_range(dashboard._provider_description(name, None))
    assert_in_range(dashboard._provider_performance_description(name))
    assert_in_range(dashboard._provider_description(name, {}))  # no priced row


# --- model pages --------------------------------------------------------------------


def test_model_detail_snippet_is_in_range_for_any_name_length() -> None:
    for length in range(201):
        name = " ".join(["Model"] * 40)[:length].strip()
        text = dashboard._model_detail_description(name)
        assert_in_range(text)
        if len(name) <= 80:
            assert_whole(text)
            assert text.startswith(f"Compare every TrustedRouter route for {name}")


def _model(name: str, *, rerank: bool = False) -> Model:
    return Model(id="test/adversarial", name=name, provider="test", context_length=0, supports_rerank=rerank)


SCOPES = ("", "for prompts up to 200,000 tokens", "for prompts up to 1,000,000,000 tokens")


@pytest.mark.parametrize("section", dashboard.MODEL_SEO_SECTIONS)
@pytest.mark.parametrize("rerank", [False, True])
def test_model_section_snippets_are_in_range_for_any_model(
    monkeypatch: pytest.MonkeyPatch, section: str, rerank: bool,
) -> None:
    for scope, length in product(SCOPES, range(141)):
        monkeypatch.setattr(dashboard, "_headline_prompt_scope", lambda model, endpoints, scope=scope: scope)
        name = " ".join(["Model"] * 30)[:length].strip()
        text = dashboard._model_section_description(_model(name, rerank=rerank), section)
        assert_in_range(text)
        if length <= 80:
            assert_whole(text)
            assert name in text
        if scope and section == "pricing" and not rerank and length <= 60:
            assert text.startswith(f"Headline prices apply {scope}.")
    for name in NAMES:
        assert_in_range(dashboard._model_section_description(_model(name, rerank=rerank), section))


def _offer(name: str, provider_name: str, *, split_price: bool, lowest: bool) -> LaunchOfferFacts:
    return LaunchOfferFacts(
        model_id="fortanix/glm-5.3-flash",
        model_name=name,
        provider_name=provider_name,
        input_microdollars=10_000,
        output_microdollars=1_234_567_890 if split_price else 10_000,
        others_input_microdollars=2_000_000_000 if lowest else None,
        others_output_microdollars=2_000_000_000 if lowest else None,
    )


@pytest.mark.parametrize("name", NAMES)
def test_launch_offer_snippet_and_title_are_in_range(name: str) -> None:
    claim = " ".join(f", the lowest {name} price on TrustedRouter".split())
    for provider_name, split_price in product(["Fortanix", "", SPACED_80], [False, True]):
        # The named wording without the claim, up to its end date and before any
        # tail; None when the names are too long for it and are left out.
        _, plain = dashboard._launch_offer_title_description(
            _offer(name, provider_name, split_price=split_price, lowest=False)
        )
        end = f"Ends {_offer(name, provider_name, split_price=split_price, lowest=False).end_label}."
        named = " ".join(f"{name} on {provider_name}:".split())
        core = plain[: plain.index(end) + len(end)] if plain.startswith(named) and end in plain else None
        for lowest in (False, True):
            offer = _offer(name, provider_name, split_price=split_price, lowest=lowest)
            assert offer.lowest is lowest
            title, description = dashboard._launch_offer_title_description(offer)
            assert 0 < len(seo_title(title)) <= SEO_TITLE_MAX_LENGTH
            # Never cut: names too long to quote are left out whole.
            assert_whole(description)
            # The claim appears exactly when it is true and fits whole.
            claim_fits = core is not None and len(core) + len(claim) <= HIGH
            assert ("lowest" in description) is (lowest and claim_fits), description


def test_launch_offer_snippet_keeps_the_lowest_claim_whenever_it_fits() -> None:
    # A provider name this long puts the wording without the claim in range too.
    provider_name = "Fortanix Confidential AI Inference Hub"
    _, without = dashboard._launch_offer_title_description(_offer("GLM", provider_name, split_price=False, lowest=False))
    assert_whole(without)
    _, description = dashboard._launch_offer_title_description(_offer("GLM", provider_name, split_price=False, lowest=True))
    assert description == without.replace(
        "in and out.", "in and out, the lowest GLM price on TrustedRouter.",
    )
    assert_whole(description)


@pytest.mark.parametrize(
    ("others_input", "others_output"),
    [(10_000, 10_000), (10_000, 2_000_000_000), (2_000_000_000, 10_000)],
)
def test_launch_offer_snippet_makes_no_lowest_claim_when_another_route_costs_the_same(
    others_input: int, others_output: int,
) -> None:
    # Another route matches the offer's own input or output price: a tie, not the lowest.
    offer = replace(
        _offer("GLM 5.3 Flash", "Fortanix", split_price=False, lowest=True),
        others_input_microdollars=others_input, others_output_microdollars=others_output,
    )
    assert not offer.lowest
    title, description = dashboard._launch_offer_title_description(offer)
    assert "lowest" not in description and "lowest" not in title
    assert description == dashboard._launch_offer_title_description(
        _offer("GLM 5.3 Flash", "Fortanix", split_price=False, lowest=False)
    )[1]


def test_launch_offer_snippet_without_the_lowest_claim_is_padded_whole() -> None:
    _, description = dashboard._launch_offer_title_description(
        _offer("GLM 5.3 Flash", "Fortanix", split_price=False, lowest=False)
    )
    assert description == (
        "GLM 5.3 Flash on Fortanix: 1¢ per million tokens in and out. Zero data retention. "
        "Ends Nov 27, 2026. See token pricing and context limits."
    )


# --- comparison pages -------------------------------------------------------------

# Summaries as `_comparison_summary_sentences` gives them: one sentence per item.
SUMMARIES: tuple[tuple[str, ...], ...] = (
    (),
    ("Each model is served by one provider.",),
    ("Beta has more providers to fall back on.",),
    (
        "Alpha has the lower price per 1M input + 1M output tokens, more providers to fall back on "
        "and the larger context window (1,048,576 vs 262,144 tokens).",
        "Beta has the shorter median time to first token on its fastest sampled route.",
    ),
    (
        "Alpha has the lower price per 1M input + 1M output tokens, more providers to fall back on, "
        "the larger context window (1,048,576 vs 262,144 tokens) and the shorter median time to "
        "first token on its fastest sampled route.",
    ),
    ("Z " * 200,),
)


def _summary_sentences(left: Model, right: Model, **values: int | None) -> tuple[str, ...]:
    return dashboard._comparison_summary_sentences(left, right, **values)  # type: ignore[arg-type]


@pytest.mark.parametrize("sentences", SUMMARIES)
def test_comparison_snippet_is_in_range_for_any_pair(sentences: tuple[str, ...]) -> None:
    for left_name, right_name, both_timed, shows_price in product(
        NAMES, ["Y", SPACED_80], [False, True], [False, True],
    ):
        left = Model(id="test/left", name=left_name, provider="test", context_length=0)
        right = Model(id="test/right", name=right_name, provider="test", context_length=0)
        comparison = {"summary_sentences": sentences, "both_timed": both_timed, "shows_price": shows_price}
        assert_in_range(dashboard._seo_comparison_description(left, right, comparison))


# Three featured pairs and the one with its own hook, the Gemma coding pair.
FEATURED_SAMPLE = sorted({*sorted(dashboard._FEATURED_COMPARISON_PAIRS)[:3], dashboard._GEMMA_CODING_PAIR})
KEY_CLAIMS = ("one TrustedRouter key", "one API key")


def test_the_featured_sample_includes_the_gemma_coding_pair() -> None:
    assert dashboard._GEMMA_CODING_PAIR in FEATURED_SAMPLE
    assert set(FEATURED_SAMPLE) <= dashboard._FEATURED_COMPARISON_PAIRS


@pytest.mark.parametrize("routes", [0, 1])
@pytest.mark.parametrize("pair", FEATURED_SAMPLE)
def test_featured_comparison_snippet_and_title_are_in_range(pair: tuple[str, str], routes: int) -> None:
    for left_name, right_name, contexts, prices in product(
        NAMES,
        ["Y", SPACED_80],
        [(0, 0), (8_192, 8_192), (1_048_576, 2_000)],
        [(None, None), ("$0.23", "$2.80"), ("$123,456.78", "$0.0000001")],
    ):
        left = Model(id=pair[0], name=left_name, provider="test", context_length=contexts[0])
        right = Model(id=pair[1], name=right_name, provider="test", context_length=contexts[1])
        comparison = {
            "summary_sentences": (), "left_price": prices[0], "right_price": prices[1],
            "left_routes": routes, "right_routes": routes,
        }
        text = dashboard._seo_comparison_description(left, right, comparison)
        assert_in_range(text)
        # One key runs both on credits only when both have a Credits route.
        assert routes or not any(claim in text for claim in KEY_CLAIMS), text
        # The hygiene test's title rule: identity first; past 60 characters, nothing else.
        title = dashboard._seo_comparison_title(left, right, comparison)
        identity = " ".join(" vs ".join(dashboard._comparison_heading_names(left, right)).split())
        assert title.startswith(identity)
        assert len(title) <= SEO_TITLE_MAX_LENGTH or title == identity


def test_comparison_snippets_read_whole_for_real_pair_shapes() -> None:
    alpha = Model(id="test/alpha", name="Alpha", provider="test", context_length=200_000)
    beta = Model(id="test/beta", name="Beta", provider="test", context_length=100_000)

    def snippet(sentences: tuple[str, ...], left: Model = alpha, right: Model = beta) -> str:
        return dashboard._seo_comparison_description(
            left, right, {"summary_sentences": sentences, "shows_price": True},
        )

    for sentences in SUMMARIES[:5]:
        assert_whole(snippet(sentences))
    # The first sentence alone would fill the snippet with one name; both names
    # take the place of its token counts.
    first_sentence = SUMMARIES[3][0]
    assert_whole(first_sentence)
    assert snippet(SUMMARIES[3]) == (
        f"{first_sentence.replace(' (1,048,576 vs 262,144 tokens)', '')} Compare Alpha and Beta."
    )
    # Too long even alone: drop the token-count detail, keeping every claim, when
    # the names are too long to add. The summary names the model with its
    # publisher; the heading names it without.
    labs_alpha = Model(id="test/alpha", name="Example Labs: Alpha", provider="test", context_length=200_000)
    summary = (
        "Example Labs Alpha has the lower price per 1M input + 1M output tokens, more providers "
        "to fall back on and the larger context window (1,048,576 vs 65,536 tokens)."
    )
    assert len(summary) > HIGH
    long_beta = Model(id="test/beta", name="Beta " * 15, provider="test", context_length=100_000)
    assert snippet((summary,), labs_alpha, long_beta) == summary.replace(" (1,048,576 vs 65,536 tokens)", "")
    # With room for both names, they follow the same claims.
    assert snippet((summary,), labs_alpha) == (
        f"{summary.replace(' (1,048,576 vs 65,536 tokens)', '')} Compare Alpha and Beta."
    )
    # A sentence about neither model is never edited: it is quoted whole or not at all.
    stranger = summary.replace("Example Labs Alpha", "Zqz Example Laboratory Model")
    assert len(stranger) > HIGH
    assert snippet((stranger,), alpha, long_beta) == (
        "Compare price, context, and privacy for these two models on TrustedRouter. "
        "See them side by side below. Each model links to its overview page."
    )
    # Four advantages: keep the first one whole rather than cut the list.
    assert snippet(SUMMARIES[4]) == (
        "Alpha has the lower price per 1M input + 1M output tokens. "
        "Compare price, context, and privacy for Alpha and Beta. See them side by side below."
    )


CLAIMS_FOUR = (
    "has the lower price per 1M input + 1M output tokens, more providers to fall back on, "
    "the larger context window (1,048,576 vs 65,536 tokens) and the shorter median time to "
    "first token on its fastest sampled route."
)
CLAIMS_THREE = (
    "has the lower price per 1M input + 1M output tokens, more providers to fall back on "
    "and the larger context window (1,048,576 vs 65,536 tokens)."
)


# Real catalog names whose parentheses are part of the name, not detail to drop.
PARENTHESIZED_NAMES = (
    "Kimi-K3.1-Pro (US)",
    "Decision Models s1-fast (EU)",
    "GLM 5.3 Flash (Fortanix)",
    "DeepSeek v4.1 Flash (1017)",
    "Aion-RP 1.0 (8B)",
    "Decision Models s1-vision (GLOBAL)",
)


def _assert_names_whole(text: str, *names: str) -> None:
    for name in names:
        bare = name.rpartition(" (")[0]
        assert bare not in text.replace(name, ""), (name, text)


@pytest.mark.parametrize(
    ("left_name", "right_name"), list(zip(PARENTHESIZED_NAMES, PARENTHESIZED_NAMES[::-1], strict=True)),
)
def test_comparison_snippet_keeps_parenthesized_model_names_in_every_wording(
    left_name: str, right_name: str,
) -> None:
    left = Model(id="test/left", name=left_name, provider="test", context_length=1_048_576)
    right = Model(id="test/right", name=right_name, provider="test", context_length=65_536)
    for (left_total, right_total), (left_routes, right_routes), measured in product(
        [(100, 200), (200, 100), (100, 100), (0, 100)],
        [(3, 1), (1, 3), (2, 2), (1, 1), (0, 1)],
        [(None, None), (100, 200), (200, 100), (100, 100)],
    ):
        sentences = _summary_sentences(
            left, right, left_total=left_total, right_total=right_total, left_routes=left_routes,
            right_routes=right_routes, left_measured=measured[0], right_measured=measured[1],
        )
        text = dashboard._seo_comparison_description(
            left, right,
            {
                "summary_sentences": sentences, "both_timed": measured[0] is not None,
                "shows_price": 0 not in (left_total, right_total),
            },
        )
        assert_whole(text)
        _assert_names_whole(text, left_name, right_name)
    # The first sentence with every claim keeps the parentheses whatever it drops.
    for claims in (CLAIMS_FOUR, CLAIMS_THREE):
        _assert_names_whole(
            dashboard._seo_comparison_description(left, right, {"summary_sentences": (f"{left_name} {claims}",)}),
            left_name, right_name,
        )


def test_comparison_snippet_wordings_drop_only_the_token_counts() -> None:
    kimi = Model(id="test/left", name="Kimi-K3.1-Pro (US)", provider="test", context_length=1_048_576)
    s1 = Model(id="test/right", name="Decision Models s1-fast (EU)", provider="test", context_length=65_536)
    long_s1 = Model(id="test/right", name="Decision Models s1-fast (EU) " * 3, provider="test", context_length=65_536)

    def snippet(claims: str, right: Model) -> str:
        return dashboard._seo_comparison_description(
            kimi, right, {"summary_sentences": (f"Kimi-K3.1-Pro (US) {claims}",), "shows_price": True},
        )

    first_claim = "Kimi-K3.1-Pro (US) has the lower price per 1M input + 1M output tokens."
    # The first claim and both names.
    assert snippet(CLAIMS_FOUR, s1) == f"{first_claim} Compare Kimi-K3.1-Pro (US) and Decision Models s1-fast (EU)."
    # Names too long to add: every claim without the token counts, or the first claim.
    assert snippet(CLAIMS_THREE, long_s1) == (
        "Kimi-K3.1-Pro (US) has the lower price per 1M input + 1M output tokens, more providers to fall back on "
        "and the larger context window."
    )
    assert snippet(CLAIMS_FOUR, long_s1) == (
        f"{first_claim} Compare price, context, and privacy. See them side by side below."
    )


def test_comparison_snippet_names_both_models_whenever_they_fit() -> None:
    alpha = Model(id="test/alpha", name="Alpha", provider="test", context_length=200_000)
    beta = Model(id="test/beta", name="Beta", provider="test", context_length=100_000)
    summaries = list(SUMMARIES[:5])
    for totals, routes, measured in product(
        [(100, 200), (200, 100), (100, 100), (0, 100)],
        [(3, 1), (1, 3), (2, 2), (1, 1), (0, 1), (0, 0)],
        [(None, None), (100, 200), (200, 100), (100, 100)],
    ):
        summaries.append(_summary_sentences(
            alpha, beta, left_total=totals[0], right_total=totals[1], left_routes=routes[0],
            right_routes=routes[1], left_measured=measured[0], right_measured=measured[1],
        ))
    # Today's wording names one model and is already in range on its own, yet a
    # wording that names both fits too, so that one wins.
    one_sided = (
        "Alpha has the lower price per 1M input + 1M output tokens, more providers to fall back on "
        "and the larger context window (200,000 vs 100,000 tokens)."
    )
    assert (one_sided,) in summaries and LOW <= len(one_sided) <= HIGH
    for sentences, shows_price in product(summaries, [False, True]):
        text = dashboard._seo_comparison_description(
            alpha, beta, {"summary_sentences": sentences, "shows_price": shows_price},
        )
        assert_whole(text)
        assert "Alpha" in text and "Beta" in text, text


def test_comparison_snippet_names_what_its_table_compares() -> None:
    # The price row needs a price for both models (speech, video and fetch
    # models often have none), and the speed rows need both timed.
    alpha = Model(id="test/alpha", name="Alpha", provider="test", context_length=200_000)
    beta = Model(id="test/beta", name="Beta", provider="test", context_length=100_000)
    for sentences, shows_price, both_timed in product(SUMMARIES[:3], [False, True], [False, True]):
        text = dashboard._seo_comparison_description(
            alpha, beta, {"summary_sentences": sentences, "shows_price": shows_price, "both_timed": both_timed},
        )
        assert_whole(text)
        assert ("price" in text) is shows_price, text
        assert ("speed" in text) is both_timed, text
    unpriced = dashboard._seo_comparison_description(alpha, beta, {"summary_sentences": SUMMARIES[1]})
    assert unpriced == (
        "Each model is served by one provider. Compare context and privacy for Alpha and Beta on TrustedRouter. "
        "See them side by side below."
    )
    timed = dashboard._seo_comparison_description(alpha, beta, {"summary_sentences": SUMMARIES[1], "both_timed": True})
    assert "Compare speed, context, and privacy for Alpha and Beta" in timed


# --- core pages whose snippet quotes data --------------------------------------------


@pytest.mark.parametrize("floor", ["", "1¢", "0.5¢", "12.5¢", "$1.23", "$123,456.78", "x" * 40, "y" * 200])
def test_free_llm_api_snippet_is_in_range_for_any_floor(floor: str) -> None:
    page = dashboard._free_llm_api_page(dashboard.PUBLIC_PAGES["free-llm-api"], floor)
    assert_in_range(page.description)
    if len(floor) <= 30:
        assert_whole(page.description)
    if floor and len(floor) <= 30:
        assert f"models start at {floor} per million tokens" in page.description


@pytest.mark.parametrize("period", ["", "May 2026", "September 2026", "Q" * 60])
@pytest.mark.parametrize("count", ["0", "44", "1,234,567", "9" * 40])
def test_benchmark_report_snippet_is_in_range(period: str, count: str) -> None:
    view = {"period_label": period, "provider_count_label": count, "model_count_label": count}
    text = dashboard._benchmark_report_description(view)
    assert_in_range(text)
    if len(period) <= 14 and len(count) <= 9:
        assert_whole(text)


@pytest.mark.parametrize("name", NAMES)
def test_data_derived_titles_fit_the_title_budget(name: str) -> None:
    for title in (
        f"{name} Models, Pricing & Privacy | TrustedRouter",
        f"{name} Speed, Uptime and Throughput | TrustedRouter",
        f"{name} API, Pricing and Providers | TrustedRouter",
        f"{name} Pricing | TrustedRouter",
        f"{name} LLM Provider Benchmark Report | TrustedRouter",
    ):
        assert 0 < len(seo_title(title)) <= SEO_TITLE_MAX_LENGTH


# --- the rendered BytePlus page --------------------------------------------------------


def _quoted_by_the_page(row: dict[str, object]) -> bool:
    """The BytePlus page quotes the first row priced per token on both sides."""
    return bool(row["min_prompt_microdollars"]) and row["completion_price"] != "selected route"


@pytest.mark.parametrize(
    ("model_name", "prompt", "completion"),
    [
        ("glm-5-4", "$1.477/1M", "$4.642/1M"),  # the 2026-12-05 refresh row (112 characters before)
        ("x", "$0/1M", "$0/1M"),
        ("", "", ""),
        (SPACED_80, "$0.5275/1M to $2.6375/1M", "$123,456.789/1M to $987,654.321/1M"),
        ("A" * 80, "$1/1M", "$2/1M"),
        # Characters the page escapes, and characters outside ASCII: the
        # rendered snippet decodes to exactly the text that was measured.
        ('R&D "Seed" <Pro> Modèle 日本語', "€1,477/1M & up", "¥4.642/1M \"list\""),
        ("Ünïcödé & Co. " * 6, "$1/1M", "$2/1M"),
    ],
)
def test_rendered_byteplus_page_snippet_survives_any_priced_row(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, model_name: str, prompt: str, completion: str,
) -> None:
    real_rows = dashboard._provider_model_rows
    quoted: dict[str, object] = {}

    def rows(provider_slug: str, *, test_mode: bool = False) -> list[dict[str, object]]:
        copies = [dict(row) for row in real_rows(provider_slug, test_mode=test_mode)]
        priced = next(row for row in copies if _quoted_by_the_page(row))
        priced.update(name=model_name, prompt_price=prompt, completion_price=completion)
        quoted.update(priced)
        return copies

    monkeypatch.setattr(dashboard, "_provider_model_rows", rows)
    response = client.get("/providers/byteplus")
    assert response.status_code == 200
    page = _SeoParser()
    page.feed(response.text)
    assert_in_range(page.description or "")
    assert page.description == dashboard._provider_description(dashboard.PROVIDERS["byteplus"].name, quoted)


def _byteplus_rows_with(monkeypatch: pytest.MonkeyPatch, *extra: dict[str, object]) -> list[dict[str, object]]:
    """BytePlus rows with `extra` rows sorted ahead of the catalog's own."""
    real_rows = dashboard._provider_model_rows
    catalog = [dict(row) for row in real_rows("byteplus", test_mode=True)]
    template = next(row for row in catalog if _quoted_by_the_page(row))
    added = [{**template, **row} for row in extra]

    def rows(provider_slug: str, *, test_mode: bool = False) -> list[dict[str, object]]:
        copies = [dict(row) for row in real_rows(provider_slug, test_mode=test_mode)]
        return [*(dict(row) for row in added), *copies] if provider_slug == "byteplus" else copies

    monkeypatch.setattr(dashboard, "_provider_model_rows", rows)
    return catalog


ZERO_INPUT_ROW = {
    "id": "aaa/zero-input", "name": "Zqz Zero Input", "min_prompt_microdollars": 0,
    "prompt_price": "selected route", "completion_price": "selected route",
}
ZERO_OUTPUT_ROW = {
    "id": "aaa/zero-output", "name": "Zqz Zero Output", "min_prompt_microdollars": 1_000_000,
    "prompt_price": "$1/1M", "completion_price": "selected route",
}


def test_rendered_byteplus_page_never_quotes_a_zero_priced_row(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A model billed per image or second, or a free route, has a zero token
    # price, which renders as "selected route": "costs selected route input".
    catalog = _byteplus_rows_with(monkeypatch, ZERO_INPUT_ROW, ZERO_OUTPUT_ROW)
    expected = next(row for row in catalog if _quoted_by_the_page(row))
    description, soup = _rendered(client, "/providers/byteplus")
    assert "selected route" not in description and "Zqz" not in description, description
    assert description == dashboard._provider_description(dashboard.PROVIDERS["byteplus"].name, expected)
    # The page's own pricing sentence quotes the same row.
    link = soup.find("a", string="See the model pricing row")
    assert link is not None and link["href"] == f"#model-{expected['id']}"
    assert "Zqz" not in link.parent.get_text() and "selected route" not in link.parent.get_text()


def test_rendered_byteplus_page_without_a_token_priced_row_quotes_none(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = _byteplus_rows_with(monkeypatch)

    def zero_priced(provider_slug: str, *, test_mode: bool = False) -> list[dict[str, object]]:
        return [{**row, **ZERO_INPUT_ROW, "id": row["id"]} for row in catalog]

    monkeypatch.setattr(dashboard, "_provider_model_rows", zero_priced)
    description, soup = _rendered(client, "/providers/byteplus")
    assert description == dashboard._provider_description(dashboard.PROVIDERS["byteplus"].name, None)
    assert "See the model pricing row" not in soup.get_text()


# --- every tail states a fact its page shows -------------------------------------------
#
# A tail pads a short snippet with one more sentence about the page. Each test
# below renders a page whose snippet carries tails, then checks the page for the
# fact behind every tail its builder can add, so an untrue tail fails here.

PageFacts = dict[str, Callable[[BeautifulSoup], object]]


def _rendered(client: TestClient, path: str) -> tuple[str, BeautifulSoup]:
    response = client.get(path)
    assert response.status_code == 200, path
    seo = _SeoParser()
    seo.feed(response.text)
    return seo.description or "", BeautifulSoup(response.text, "html.parser")


def _assert_tails_are_facts(
    description: str, soup: BeautifulSoup, tails: tuple[str, ...], facts: PageFacts, *, emitted: int,
) -> None:
    assert set(facts) == set(tails), "a new tail needs a fact check here"
    assert_in_range(description)
    # The page under test really carries the first `emitted` tails, in order.
    assert description.endswith(" ".join(tails[:emitted])), description
    for tail in tails:
        assert facts[tail](soup), tail


def _model_table_headers(soup: BeautifulSoup) -> list[str]:
    return [cell.get_text(strip=True) for cell in soup.select(".model-catalog thead th")]


def _model_table_rows_link_their_model_pages(soup: BeautifulSoup) -> bool:
    rows = soup.select(".model-catalog tbody tr")
    return bool(rows) and all(
        row.select_one(f'a[href="/models/{str(row["id"]).removeprefix("model-")}"]') for row in rows
    )


PROVIDER_TAIL_FACTS: PageFacts = {
    "Compare model rates below.": lambda soup: {"Input", "Output"} <= set(_model_table_headers(soup)),
    "Each row links to its model page.": _model_table_rows_link_their_model_pages,
    "The table lists context limits too.": lambda soup: "Context" in _model_table_headers(soup),
    "Routing status is listed below.": lambda soup: any(
        cell.get_text(strip=True) == "Routing status"
        and cell.find_next_sibling("td").get_text(strip=True) in {"Active", "Not routable"}
        for cell in soup.select(".panel table th")
    ),
}


def test_last_provider_tail_pads_a_short_name_with_a_long_price_row() -> None:
    row = {"name": "", "prompt_price": "$" + "9" * 80, "completion_price": "$" + "9" * 80}
    tails = dashboard._PROVIDER_PRICING_DESCRIPTION_TAILS
    assert dashboard._provider_description("B", row) == " ".join(("B pricing for .", *tails))


@pytest.mark.parametrize("routable", [True, False])
@pytest.mark.parametrize(
    ("row", "emitted"),
    [
        ({"name": "glm-5-4", "prompt_price": "$1.477/1M", "completion_price": "$4.642/1M"}, 2),
        ({"name": "", "prompt_price": "", "completion_price": ""}, 3),
    ],
)
def test_byteplus_snippet_tails_are_true_on_its_page(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, row: dict[str, str], emitted: int, routable: bool,
) -> None:
    # The Routing status row shows "Not routable" too, so its tail holds either way.
    monkeypatch.setattr(dashboard, "provider_is_routable", lambda provider: routable)
    real_rows = dashboard._provider_model_rows

    def rows(provider_slug: str, *, test_mode: bool = False) -> list[dict[str, object]]:
        copies = [dict(item) for item in real_rows(provider_slug, test_mode=test_mode)]
        next(item for item in copies if _quoted_by_the_page(item)).update(row)
        return copies

    monkeypatch.setattr(dashboard, "_provider_model_rows", rows)
    description, soup = _rendered(client, "/providers/byteplus")
    # The fourth tail never pads "BytePlus ModelArk"; the test above reaches it.
    _assert_tails_are_facts(
        description, soup, dashboard._PROVIDER_PRICING_DESCRIPTION_TAILS, PROVIDER_TAIL_FACTS, emitted=emitted,
    )


def _closing_band_tries_both(soup: BeautifulSoup) -> bool:
    band = soup.select_one(".compare-band h2")
    return band is not None and re.fullmatch(r"Try .+ and .+ with one key\.", band.get_text(strip=True)) is not None


def _board_cells(soup: BeautifulSoup, row: str, part: str) -> list[str]:
    return [cell.get_text(strip=True) for cell in soup.select(f"tr.compare-row-{row} td .compare-{part}")]


def _both_priced_on_a_cheapest_route(soup: BeautifulSoup) -> bool:
    subs = _board_cells(soup, "price", "sub")
    return len(subs) == 2 and all(sub.endswith("cheapest route") for sub in subs)


def _both_on_credits(soup: BeautifulSoup) -> bool:
    counts = _board_cells(soup, "routes", "val")
    return len(counts) == 2 and all(int(count) > 0 for count in counts)


def _compared_ids(soup: BeautifulSoup) -> list[str]:
    return [code.get_text() for code in soup.select('table.compare-table thead code[id^="compare-id-"]')]


COMPARISON_TAIL_FACTS: PageFacts = {
    "See them side by side below.": lambda soup: (
        soup.select_one("#compare-table-heading").get_text(strip=True) == "Side by side:"
        and soup.select_one("table.compare-table")
    ),
    "Prices use each model's cheapest route.": lambda soup: (
        _both_priced_on_a_cheapest_route(soup)
        and "on the cheapest route" in soup.select_one(".compare-note").get_text()
    ),
    "Try both with one TrustedRouter key.": lambda soup: _both_on_credits(soup) and _closing_band_tries_both(soup),
    "Each model links to its overview page.": lambda soup: len(_compared_ids(soup)) == 2 and all(
        link is not None and link.get_text(strip=True) == "Overview"
        for link in (soup.select_one(f'.compare-links a[href="/models/{model_id}"]') for model_id in _compared_ids(soup))
    ),
    "Each model's API ID is in the table.": lambda soup: len(_compared_ids(soup)) == 2 and all(_compared_ids(soup)),
}
ALL_COMPARISON_TAILS = dashboard._comparison_description_tails(
    {"priced_routes": (object(), object()), "left_routes": 1, "right_routes": 1}, featured=False,
)
assert set(ALL_COMPARISON_TAILS) == set(COMPARISON_TAIL_FACTS), "a new tail needs a fact check here"


def _assert_comparison_tails_are_this_pairs_facts(
    client: TestClient, left: Model, right: Model, *, featured: bool,
) -> tuple[str, tuple[str, ...]]:
    description, soup = _rendered(client, f"/compare/models/{left.id}/vs/{right.id}")
    view = dashboard._comparison_view(left, right, test_mode=True)
    tails = dashboard._comparison_description_tails(view, featured=featured)
    # A snippet mentions price only when the table has a price row.
    price_row = soup.select_one("tr.compare-row-price") is not None
    assert view["shows_price"] is price_row
    if "price" in description.lower():
        assert price_row, description
    # The conditional tails follow what this page's table shows.
    assert ("Prices use each model's cheapest route." in tails) is _both_priced_on_a_cheapest_route(soup)
    assert ("Try both with one TrustedRouter key." in tails) is (_both_on_credits(soup) and not featured)
    for tail in tails:
        assert COMPARISON_TAIL_FACTS[tail](soup), tail
    # Only a pair with both models on Credits is offered one key.
    if "one TrustedRouter key" in description or "one API key" in description:
        assert _both_on_credits(soup), description
    # Whatever the snippet carries is the start of this pair's own list; a
    # featured snippet's own "Try both ..." hook is not a tail.
    candidates = [tail for tail in ALL_COMPARISON_TAILS if not (featured and tail.startswith("Try both"))]
    emitted = [tail for tail in candidates if tail in description]
    assert emitted == list(tails[: len(emitted)]), (description, tails)
    if emitted:
        assert description.endswith(" ".join(emitted)), description
    return description, tails


def _serve_without_credits(monkeypatch: pytest.MonkeyPatch, model: Model) -> None:
    drop_routes(monkeypatch, model.id)
    serve_on_fixture_route(monkeypatch, model.id, "gmi", author="gmi", usage_type="BYOK")


@pytest.mark.parametrize("featured", [False, True])
@pytest.mark.parametrize("without_credits", [(), ("left",), ("right",), ("left", "right")])
def test_comparison_tails_follow_each_pairs_data(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, featured: bool, without_credits: tuple[str, ...],
) -> None:
    # A sitemap pair whose two models each have a priced Credits route; then one
    # model, or both, served only on the customer's own provider key.
    left, right = next(
        (left, right) for left, right in dashboard._model_comparison_pairs()
        if ((left.id, right.id) in dashboard._FEATURED_COMPARISON_PAIRS) is featured
        and all(dashboard._cheapest_priced_route(model) for model in (left, right))
    )
    for side in without_credits:
        _serve_without_credits(monkeypatch, left if side == "left" else right)
    _, tails = _assert_comparison_tails_are_this_pairs_facts(client, left, right, featured=featured)
    assert ("Prices use each model's cheapest route." in tails) is not without_credits
    assert ("Try both with one TrustedRouter key." in tails) is (not without_credits and not featured)


def _fixture_model(monkeypatch: pytest.MonkeyPatch, model_id: str, name: str, *, credits: bool) -> Model:
    model = Model(id=model_id, name=name, provider="gmi", context_length=0)
    drop_routes(monkeypatch, model_id)
    serve_on_fixture_route(
        monkeypatch, model_id, "gmi", author="gmi", model=model, usage_type="Credits" if credits else "BYOK",
        prompt_price_microdollars_per_million_tokens=0, completion_price_microdollars_per_million_tokens=0,
    )
    return model


def test_comparison_snippet_without_credits_routes_pads_only_with_what_its_page_shows(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Neither model has a Credits route or a context window, so the summary is
    # empty and the snippet needs tails; none may promise a price or one key.
    left = _fixture_model(monkeypatch, "fixturelab/alpha-one", "Alpha One", credits=False)
    right = _fixture_model(monkeypatch, "fixturelab/beta-two", "Beta Two", credits=False)
    description, tails = _assert_comparison_tails_are_this_pairs_facts(client, left, right, featured=False)
    assert tails == ("See them side by side below.", "Each model links to its overview page.", "Each model's API ID is in the table.")
    # Nor a price: neither model has one, so the table has no price row.
    assert description == (
        "Compare context and privacy for Alpha One and Beta Two on TrustedRouter. "
        "See them side by side below. Each model links to its overview page."
    )


def test_comparison_snippet_on_credits_pads_with_the_one_key_tail(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Both on Credits but unpriced, and names too long to quote: the one-key tail is true.
    left = _fixture_model(monkeypatch, "fixturelab/alpha-one", "Alpha " + SPACED_80, credits=True)
    right = _fixture_model(monkeypatch, "fixturelab/beta-two", "Beta " + SPACED_80, credits=True)
    description, tails = _assert_comparison_tails_are_this_pairs_facts(client, left, right, featured=False)
    assert "Prices use each model's cheapest route." not in tails
    assert description == (
        "Each model is served by one provider. Compare context and privacy. "
        "See them side by side below. Try both with one TrustedRouter key."
    )


def _muted_copy(soup: BeautifulSoup) -> str:
    return " ".join(node.get_text(" ", strip=True) for node in soup.select(".muted-copy"))


RERANK_TAIL_FACTS: PageFacts = {
    "The query counts once per document.": lambda soup: "counting the query once per document" in _muted_copy(soup),
    "Prices are in US dollars.": lambda soup: "Prices are USD per million input tokens" in _muted_copy(soup),
    "Rerank is not yet on AWS or Azure.": lambda soup: (
        "Rerank is not yet served on the AWS or Azure API hosts." in _muted_copy(soup)
    ),
    "See the docs for the request format.": lambda soup: soup.select_one('.muted-copy a[href="/docs#rerank"]'),
}


@pytest.mark.parametrize(
    ("model_id", "section", "tails", "emitted"),
    [
        ("voyage/rerank-3", "pricing", dashboard._RERANK_PRICING_DESCRIPTION_TAILS, 2),
        ("voyage/rerank-3", "api", dashboard._RERANK_API_DESCRIPTION_TAILS, 1),
        ("cohere/rerank-5-fast", "pricing", dashboard._RERANK_PRICING_DESCRIPTION_TAILS, 1),
        ("cohere/rerank-5-fast", "api", dashboard._RERANK_API_DESCRIPTION_TAILS, 1),
    ],
)
def test_rerank_section_snippet_tails_are_true_on_its_page(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    model_id: str, section: str, tails: tuple[str, ...], emitted: int,
) -> None:
    bypass_catalog_caches(monkeypatch)
    model = install_public_rerank_models(monkeypatch, tmp_path)[model_id]
    assert model.supports_rerank and is_publicly_listed(model)
    description, soup = _rendered(client, f"/models/{model.id}/{section}")
    _assert_tails_are_facts(
        description, soup, tails, {tail: RERANK_TAIL_FACTS[tail] for tail in tails}, emitted=emitted,
    )


# --- a name too long to quote is left out whole, never cut ------------------------------
#
# The end of a name often tells one model from another ("(US)", "-fast", "v2.7"),
# so a cut name would point at a different model. Past the longest name a wording
# can hold, the snippet leaves the name out instead.

SUFFIXES = (" (US)", "-fast", " v2.7")


def _suffixed_names(body: str) -> list[str]:
    """Names of every length up to about 220 characters, each ending in a distinguishing suffix."""
    return [f"{(body * 60)[:length].strip()}{suffix}" for suffix in SUFFIXES for length in range(3, 216)]


# Spaced and unspaced bodies; no other text on these pages contains "Qvx" or "Zqz".
LONG_NAMES = _suffixed_names("Qvx Model ") + _suffixed_names("Zq")


def assert_name_whole_or_absent(text: str, name: str) -> None:
    name = " ".join(name.split())
    assert name in text or name[:3] not in text, (name, text)


def test_model_detail_snippet_drops_a_name_too_long_to_quote() -> None:
    text = dashboard._model_detail_description("A" * 119 + " (US)")
    assert text == (
        "Compare every TrustedRouter route for this model, including token pricing, context limits, "
        "privacy policy, and regional availability."
    )
    # The longest name the shortest wording holds is still quoted whole.
    longest = "A" * 116 + " (US)"
    assert dashboard._model_detail_description(longest) == f"Compare every TrustedRouter route for {longest}."


def test_model_snippets_quote_a_long_name_whole_or_leave_it_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dashboard, "_headline_prompt_scope", lambda model, endpoints: SCOPES[1])
    for name in LONG_NAMES:
        detail = dashboard._model_detail_description(name)
        assert_whole(detail)
        assert_name_whole_or_absent(detail, name)
        for rerank in (False, True):
            model = _model(name, rerank=rerank)
            shown = dashboard.model_display_name(model)
            for section in dashboard.MODEL_SEO_SECTIONS:
                text = dashboard._model_section_description(model, section)
                assert_whole(text)
                assert_name_whole_or_absent(text, shown)


def test_provider_snippets_quote_a_long_name_whole_or_leave_it_out() -> None:
    row = {"name": "glm-5-4", "prompt_price": "$1.477/1M", "completion_price": "$4.642/1M"}
    for name in LONG_NAMES:
        for text in (
            dashboard._provider_description(name, None),
            dashboard._provider_description(name, row),
            dashboard._provider_performance_description(name),
        ):
            assert_whole(text)
            assert_name_whole_or_absent(text, name)
        # A long model name in the quoted price row: the provider name still fits.
        text = dashboard._provider_description("BytePlus ModelArk", {**row, "name": name})
        assert_whole(text)
        assert_name_whole_or_absent(text, name)
        assert text.startswith("BytePlus ModelArk pricing"), text


def test_launch_offer_snippet_quotes_long_names_whole_or_leaves_them_out() -> None:
    for name, lowest in product(LONG_NAMES, [False, True]):
        for model_name, provider_name in ((name, "Fortanix"), ("GLM 5.3 Flash", name)):
            _, text = dashboard._launch_offer_title_description(
                _offer(model_name, provider_name, split_price=False, lowest=lowest)
            )
            assert_whole(text)
            assert_name_whole_or_absent(text, model_name)
            assert_name_whole_or_absent(text, provider_name)


# Which model wins which metric: (left wins price, routes, context, speed). The
# summary's first sentence opens with the left model's name in the first three
# and with the right model's name in the last.
ADVANTAGE_SPLITS = (
    (True, True, True, False),
    (True, True, True, True),
    (False, False, False, True),
    (False, False, False, False),
)


def _comparison_cases(left_name: str, right_name: str) -> list[tuple[Model, Model, dict[str, object]]]:
    cases: list[tuple[Model, Model, dict[str, object]]] = []
    for price, routes, context, speed in ADVANTAGE_SPLITS:
        left = Model(id="test/left", name=left_name, provider="test", context_length=1_048_576 if context else 65_536)
        right = Model(id="test/right", name=right_name, provider="test", context_length=65_536 if context else 1_048_576)
        sentences = _summary_sentences(
            left, right, left_total=100 if price else 200, right_total=200 if price else 100,
            left_routes=3 if routes else 1, right_routes=1 if routes else 3,
            left_measured=100 if speed else 200, right_measured=200 if speed else 100,
        )
        cases.append((left, right, {"summary_sentences": sentences, "shows_price": True, "both_timed": True}))
    for sentences in (("Each model is served by one provider.",), ()):
        left = Model(id="test/left", name=left_name, provider="test", context_length=1_048_576)
        right = Model(id="test/right", name=right_name, provider="test", context_length=65_536)
        cases.append((left, right, {"summary_sentences": sentences, "shows_price": False}))
    return cases


def _assert_comparison_snippets_quote_names_whole_or_leave_them_out(left_name: str, right_name: str) -> None:
    for left, right, comparison in _comparison_cases(left_name, right_name):
        text = dashboard._seo_comparison_description(left, right, comparison)
        assert_whole(text)
        assert_no_space_before_punctuation(text)
        for model in (left, right):
            assert_name_whole_or_absent(text, dashboard.model_display_name(model))


SHORT_OTHER = "Wkp 2"


def test_comparison_snippets_quote_long_names_whole_or_leave_them_out() -> None:
    others = _suffixed_names("Wkp ") * 2
    pairs = (
        *zip(LONG_NAMES, others, strict=True),  # names of about the same length
        *zip(LONG_NAMES, others[::-1], strict=True),  # a short name against a very long one, both ways
        *((name, SHORT_OTHER) for name in LONG_NAMES),
        *((SHORT_OTHER, name) for name in LONG_NAMES),
    )
    for left_name, right_name in pairs:
        _assert_comparison_snippets_quote_names_whole_or_leave_them_out(left_name, right_name)


# Names with a sentence end (". "), clause words (" has ", " and ", ", ") or
# token-count text inside them. The snippet must never treat any of it as the
# summary's own punctuation and publish part of the name.
DOTTED_NAMES = (
    "Dr. Qvx 70B",
    "Qvx Inc. Llama 4 Scout",
    "Qvx A. B. C. (US)",
    "Qvx Inc. " + "Experimental " * 12 + "(US)",  # too long for any wording
    "Qvx has Eyes and Ears, v2.7",
    "Qvx (1,048,576 vs 65,536 tokens) Edition",
)


def test_comparison_snippets_never_cut_a_name_at_its_own_punctuation() -> None:
    others = _suffixed_names("Wkp ")[::20]
    for name in (*DOTTED_NAMES, *_suffixed_names("Qvx Inc. Model ")):
        for other in (SHORT_OTHER, *others):
            _assert_comparison_snippets_quote_names_whole_or_leave_them_out(name, other)
            _assert_comparison_snippets_quote_names_whole_or_leave_them_out(other, name)


def test_comparison_snippet_drops_a_long_dotted_name_whole() -> None:
    # Cutting the summary at its first ". " once left "Acme Inc.", padded with
    # tails into a snippet naming part of the model.
    acme = Model(id="test/left", name="Acme Inc. " + "Experimental " * 12 + "(US)", provider="test", context_length=1_048_576)
    beta = Model(id="test/right", name="Beta", provider="test", context_length=65_536)
    sentences = _summary_sentences(
        acme, beta, left_total=0, right_total=0, left_routes=0, right_routes=0, left_measured=None, right_measured=None,
    )
    assert sentences == (f"{acme.name} has the larger context window (1,048,576 vs 65,536 tokens).",)
    assert dashboard._seo_comparison_description(acme, beta, {"summary_sentences": sentences}) == (
        "Compare context and privacy for these two models on TrustedRouter. "
        "See them side by side below. Each model links to its overview page."
    )


def test_comparison_snippet_keeps_a_short_dotted_name_and_its_claims_whole() -> None:
    doctor = Model(id="test/left", name="Dr. Llama 70B", provider="test", context_length=1_048_576)
    beta = Model(id="test/right", name="Beta", provider="test", context_length=65_536)
    sentences = _summary_sentences(
        doctor, beta, left_total=100, right_total=200, left_routes=3, right_routes=1,
        left_measured=100, right_measured=200,
    )
    # Four advantages: the first is kept whole after the whole name, never "Dr.".
    assert dashboard._seo_comparison_description(doctor, beta, {"summary_sentences": sentences, "shows_price": True}) == (
        "Dr. Llama 70B has the lower price per 1M input + 1M output tokens. "
        "Compare price, context, and privacy for Dr. Llama 70B and Beta."
    )
    clauses = Model(id="test/left", name="Qvx has Eyes and Ears, v2.7", provider="test", context_length=1_048_576)
    sentences = _summary_sentences(
        clauses, beta, left_total=100, right_total=200, left_routes=3, right_routes=1,
        left_measured=100, right_measured=200,
    )
    text = dashboard._seo_comparison_description(clauses, beta, {"summary_sentences": sentences, "shows_price": True})
    assert text.startswith("Qvx has Eyes and Ears, v2.7 has the lower price per 1M input + 1M output tokens."), text


# Catalog names keep whatever whitespace they were published with. The snippet
# collapses runs of whitespace, so the summary must name each model the same way
# or the name escapes the protection above.
WHITESPACE_NAMES = (
    "Qvx  has Eyes and Ears, v2.7",  # a double space
    "Qvx\thas Eyes and Ears, v2.7",  # a tab
    " Qvx has Eyes and Ears, v2.7 ",  # leading and trailing spaces
    "Qvx\u00a0has Eyes and Ears,\u00a0v2.7",  # non-breaking spaces
    "Qvx has Eyes and Ears, v2.7 " * 5,  # a trailing space, and too long to quote
    "Qvx  (1,048,576 vs 65,536 tokens) Edition",
    "Dr.  Qvx\u00a070B",
    " Qvx Inc.\t" + "Experimental  " * 12 + "(US) ",
)
LONG_OTHER = ("Wkp " * 50).strip()  # 199 characters


def test_comparison_snippets_protect_names_with_irregular_whitespace() -> None:
    for name in WHITESPACE_NAMES:
        for other in (SHORT_OTHER, "Wkp Model 2 (EU)", LONG_OTHER):
            _assert_comparison_snippets_quote_names_whole_or_leave_them_out(name, other)
            _assert_comparison_snippets_quote_names_whole_or_leave_them_out(other, name)


# Two live catalog names end in a space (src/trusted_router/data/openrouter_snapshot.json).
# The two long ones reach the wordings that put a name right before ":" or ".",
# which shorter names never do: 85 characters, collapsed, is the BytePlus
# snippet's "pricing for {model}: ...", 99 is its "pricing for {model}.", and
# both are the performance snippet's "uptime for {name}.".
COLON_NAME = "Qvx Model " * 8 + "7000B "
PERIOD_NAME = "Qvx Model " * 9 + "Super 70B "
TRAILING_SPACE_NAMES = (
    "ByteDance: UI-TARS 7B ", "Google: Gemma 4 26B A4B ", "Qvx 70B\t", "Qvx\u00a070B\u00a0", COLON_NAME, PERIOD_NAME,
)


def test_irregular_whitespace_leaves_no_space_before_punctuation() -> None:
    """Each builder collapses the names it formats, not only the snippet as a whole."""
    row = {"name": "glm-5-4", "prompt_price": "$1.477/1M", "completion_price": "$4.642/1M"}
    for name in (*TRAILING_SPACE_NAMES, *WHITESPACE_NAMES):
        texts = [
            dashboard._provider_description(name, None),
            dashboard._provider_description(name, row),
            dashboard._provider_description("BytePlus ModelArk", {**row, "name": name}),
            dashboard._provider_performance_description(name),
            dashboard._model_detail_description(name),
            *(
                dashboard._model_section_description(_model(name, rerank=rerank), section)
                for section in dashboard.MODEL_SEO_SECTIONS
                for rerank in (False, True)
            ),
            *(
                dashboard._launch_offer_title_description(
                    _offer(model_name, provider_name, split_price=split_price, lowest=lowest)
                )[1]
                for model_name, provider_name in ((name, "Fortanix"), ("GLM 5.3 Flash", name))
                for split_price, lowest in product([False, True], [False, True])
            ),
        ]
        for text in texts:
            assert_whole(text)
            assert_no_space_before_punctuation(text)
            assert_name_whole_or_absent(text, name)
        # A featured comparison names each model as its heading does
        # ("Publisher: Name" as "Publisher Name").
        for pair in FEATURED_SAMPLE:
            for names, routes in product(((name, SHORT_OTHER), (SHORT_OTHER, name)), [0, 1]):
                left = Model(id=pair[0], name=names[0], provider="test", context_length=1_048_576)
                right = Model(id=pair[1], name=names[1], provider="test", context_length=65_536)
                for prices in ((None, None), ("$0.23", "$2.80")):
                    text = dashboard._seo_comparison_description(left, right, {
                        "summary_sentences": (), "left_price": prices[0], "right_price": prices[1],
                        "left_routes": routes, "right_routes": routes,
                    })
                    assert_whole(text)
                    assert_no_space_before_punctuation(text)
                    for heading_name in dashboard._comparison_heading_names(left, right):
                        assert_name_whole_or_absent(text, heading_name)
    # The live names are short enough to be quoted, so the check above saw them.
    for name in TRAILING_SPACE_NAMES[:2]:
        assert dashboard._model_detail_description(name).startswith(
            f"Compare every TrustedRouter route for {name.strip()}, including"
        )
    # And the long names reached the wordings that end a name with ":" or ".".
    colon, period = COLON_NAME.strip(), PERIOD_NAME.strip()
    assert (len(colon), len(period)) == (85, 99)
    assert dashboard._provider_description("BytePlus ModelArk", {**row, "name": COLON_NAME}) == (
        f"BytePlus ModelArk pricing for {colon}: $1.477/1M input, $4.642/1M output."
    )
    assert dashboard._provider_description("BytePlus ModelArk", {**row, "name": PERIOD_NAME}) == (
        f"BytePlus ModelArk pricing for {period}."
    )
    for name in (colon, period):
        assert dashboard._provider_performance_description(f"{name} ") == f"Review measured TTFT and uptime for {name}."


def test_comparison_snippet_keeps_a_double_spaced_name_whole_against_a_long_name() -> None:
    # A double space once kept the name from matching the summary, so the
    # first-advantage cut ran inside it and published "Qvx has Eyes.".
    for name in ("Qvx  has Eyes and Ears, v2.7", "Qvx\u00a0has Eyes and Ears, v2.7"):
        left = Model(id="test/left", name=name, provider="test", context_length=1_048_576)
        right = Model(id="test/right", name=LONG_OTHER, provider="test", context_length=65_536)
        sentences = _summary_sentences(
            left, right, left_total=100, right_total=200, left_routes=3, right_routes=1,
            left_measured=100, right_measured=200,
        )
        text = dashboard._seo_comparison_description(
            left, right, {"summary_sentences": sentences, "shows_price": True, "both_timed": True},
        )
        assert text == (
            "Qvx has Eyes and Ears, v2.7 has the lower price per 1M input + 1M output tokens. "
            "Compare price, speed, context, and privacy."
        )


# One name is the start of the other, and the longer one goes on with words the
# summary itself uses. The summary's subject is matched longest first.
PREFIX_PAIRS = (
    ("Qvx", "Qvx has Eyes and Ears, v2.7"),
    ("Qvx has Eyes", "Qvx has Eyes and Ears, v2.7"),
    ("Qvx Inc.", "Qvx Inc. Llama 4 Scout"),
    ("Qvx", "Qvx (1,048,576 vs 65,536 tokens) Edition"),
    ("Qvx", "Qvx has the lower price, " + "Wkp " * 20 + "v2.7"),
)


@pytest.mark.parametrize(("short", "long"), PREFIX_PAIRS)
def test_comparison_snippet_opens_with_the_longer_of_two_prefix_names(short: str, long: str) -> None:
    for long_on_left in (True, False):
        left_name, right_name = (long, short) if long_on_left else (short, long)
        for left, right, comparison in _comparison_cases(left_name, right_name):
            text = dashboard._seo_comparison_description(left, right, comparison)
            assert_whole(text)
            sentences = cast(tuple[str, ...], comparison["summary_sentences"])
            if sentences and sentences[0].startswith(f"{long} has "):
                # The snippet quotes the longer name's sentence whole, or its
                # first advantage after the whole name, or leaves the name out.
                assert text.startswith(f"{long} has ") or long not in text and not text.startswith(short), text
            assert f"{short} has Eyes." not in text and "Qvx has the lower price." not in text, text


def test_comparison_snippet_opens_with_the_right_model_when_it_wins_everything() -> None:
    alpha = Model(id="test/left", name="Alpha", provider="test", context_length=65_536)
    for name in ("Dr. Qvx 70B", "Qvx  has Eyes and Ears, v2.7", "Qvx Inc. " + "Experimental " * 12 + "(US)"):
        right = Model(id="test/right", name=name, provider="test", context_length=1_048_576)
        sentences = _summary_sentences(
            alpha, right, left_total=200, right_total=100, left_routes=1, right_routes=3,
            left_measured=200, right_measured=100,
        )
        assert len(sentences) == 1 and sentences[0].startswith(f"{' '.join(name.split())} has "), sentences
        text = dashboard._seo_comparison_description(
            alpha, right, {"summary_sentences": sentences, "shows_price": True, "both_timed": True},
        )
        assert_whole(text)
        assert_name_whole_or_absent(text, name)
        if " ".join(name.split()) in text:
            assert text.startswith(f"{' '.join(name.split())} has the lower price per 1M input + 1M output tokens"), text


def test_comparison_snippet_with_a_context_tie_says_both_models() -> None:
    # Long names leave the tie note on its own: "Both" needs its noun.
    left = Model(id="test/left", name="Alpha " + SPACED_80, provider="test", context_length=128_000)
    right = Model(id="test/right", name="Beta " + SPACED_80, provider="test", context_length=128_000)
    sentences = _summary_sentences(
        left, right, left_total=0, right_total=0, left_routes=0, right_routes=0, left_measured=None, right_measured=None,
    )
    assert sentences == ("Both models have a 128,000-token context window.",)
    assert dashboard._seo_comparison_description(left, right, {"summary_sentences": sentences}) == (
        "Both models have a 128,000-token context window. Compare context and privacy. "
        "See them side by side below. Each model links to its overview page."
    )


def test_comparison_snippet_with_no_summary_names_both_models_or_neither() -> None:
    # With no summary and names too long to quote, the tails' "them" needs the
    # nameless wording's "these two models" to point at.
    long_left = Model(id="test/left", name="Alpha " + SPACED_80, provider="test", context_length=0)
    long_right = Model(id="test/right", name="Beta " + SPACED_80, provider="test", context_length=0)
    assert dashboard._seo_comparison_description(long_left, long_right, {"summary_sentences": ()}) == (
        "Compare context and privacy for these two models on TrustedRouter. "
        "See them side by side below. Each model links to its overview page."
    )
    for left_name, right_name, shows_price, both_timed in product(
        (*NAMES, long_left.name), ("Y", SPACED_80, long_right.name), [False, True], [False, True],
    ):
        left = Model(id="test/left", name=left_name, provider="test", context_length=0)
        right = Model(id="test/right", name=right_name, provider="test", context_length=0)
        text = dashboard._seo_comparison_description(
            left, right, {"summary_sentences": (), "shows_price": shows_price, "both_timed": both_timed},
        )
        assert_whole(text)
        assert text.startswith("Compare "), text
        assert "these two models" in text or all(
            " ".join(name.split()) in text for name in (left_name, right_name)
        ), text


@pytest.mark.parametrize("routes", [0, 1])
@pytest.mark.parametrize("pair", FEATURED_SAMPLE)
def test_featured_comparison_snippets_quote_long_names_whole_or_leave_them_out(
    pair: tuple[str, str], routes: int,
) -> None:
    others = _suffixed_names("Wkp ")
    # With no prices and no context windows the snippet has no facts to give.
    for name, other, prices, contexts in product(
        LONG_NAMES[::5], others[::40], [(None, None), ("$0.23", "$2.80")], [(1_048_576, 65_536), (0, 0)],
    ):
        left = Model(id=pair[0], name=name, provider="test", context_length=contexts[0])
        right = Model(id=pair[1], name=other, provider="test", context_length=contexts[1])
        text = dashboard._seo_comparison_description(
            left, right, {
                "summary_sentences": (), "left_price": prices[0], "right_price": prices[1],
                "left_routes": routes, "right_routes": routes,
            },
        )
        assert_whole(text)
        assert routes or not any(claim in text for claim in KEY_CLAIMS), text
        for model in (left, right):
            assert_name_whole_or_absent(text, dashboard.model_display_name(model))
