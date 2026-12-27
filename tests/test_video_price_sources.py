from __future__ import annotations

import pytest

from scripts.pricing.video_sources import (
    KLING_CREDITS_POLICY_URL,
    KLING_VIDEO_GUIDE_URL,
    LTX_PRICING_URL,
    RUNWAY_PRICING_URL,
    audit_video_price_sources,
    parse_kling_credit_policy,
    parse_kling_video3_rates,
    parse_ltx_rates,
    parse_runway_gen45_rate,
)

LTX_DOCUMENT = r"""
## Text-to-Video

| Model | Resolution | Cost per second |
| **ltx-2-5-fast** | `1280x720` / `720x1280` | \$0.09 |
| | `1920x1080` / `1080x1920` | \$0.13 |
| **ltx-2-5-pro** | `1280x720` / `720x1280` | \$0.12 |
| | `1920x1080` / `1080x1920` | \$0.17 |
| **ltx-2-3-fast** | `1280x720` / `720x1280` | \$0.03 |
| **ltx-2-3-fast** | `1920x1080` / `1080x1920` | \$0.06 |
| | `2560x1440` / `1440x2560` | \$0.12 |
| | `3840x2160` / `2160x3840` | \$0.24 |
| **ltx-2-3-pro** | `1280x720` / `720x1280` | \$0.04 |
| | `1920x1080` / `1080x1920` | \$0.08 |
| | `2560x1440` / `1440x2560` | \$0.16 |
| | `3840x2160` / `2160x3840` | \$0.32 |

## Image-to-Video

| Model | Resolution | Cost per second |
| **ltx-2-5-fast** | `1280x720` / `720x1280` | \$0.09 |
| | `1920x1080` / `1080x1920` | \$0.13 |
| **ltx-2-3-fast** | `1280x720` / `720x1280` | \$0.03 |
| | `1920x1080` / `1080x1920` | \$0.06 |
| **ltx-2-3-pro** | `1280x720` / `720x1280` | \$0.04 |
| | `1920x1080` / `1080x1920` | \$0.08 |

## Audio-to-Video
| **ltx-2-3-pro** | `1920x1080` | \$0.10 |
"""
RUNWAY_DOCUMENT = """
Credits can be purchased
for $0.01 per credit in the developer portal.
| `gen4.5` | 12 credits per second |
"""
KLING_POLICY = "Standard Pricing: $1 USD = 66 Credits"
KLING_GUIDE = "12 Credits/s 9 Credits/s 8 Credits/s 6 Credits/s 2 Credits/s"


def _official_documents(url: str) -> str:
    return {
        LTX_PRICING_URL: LTX_DOCUMENT,
        RUNWAY_PRICING_URL: RUNWAY_DOCUMENT,
        KLING_CREDITS_POLICY_URL: KLING_POLICY,
        KLING_VIDEO_GUIDE_URL: KLING_GUIDE,
    }[url]


def test_video_price_parsers_return_integer_upstream_rates() -> None:
    assert parse_ltx_rates(LTX_DOCUMENT)["ltx-2-3-pro"]["3840x2160"] == 320_000
    assert parse_runway_gen45_rate(RUNWAY_DOCUMENT) == 120_000
    assert parse_kling_credit_policy(KLING_POLICY) == 66
    assert parse_kling_video3_rates(KLING_GUIDE) == frozenset({2, 6, 8, 9, 12})


def test_kling_credit_parser_accepts_ssr_markup_between_words() -> None:
    document = "Standard <strong>Pricing</strong>: $1&nbsp;USD = <span>66</span> Credits"

    assert parse_kling_credit_policy(document) == 66


def test_kling_credit_parser_rejects_conflicting_prices() -> None:
    document = "Standard Pricing: $1 USD = 66 Credits Standard Pricing: $1 USD = 72 Credits"

    with pytest.raises(ValueError, match="conflicting Kling standard credit prices"):
        parse_kling_credit_policy(document)


def test_video_price_audit_accepts_current_official_contract() -> None:
    result = audit_video_price_sources(_official_documents)

    assert result.warnings == ()
    assert result.hard_failures == ()
    assert len(result.info) == 3


def test_video_price_audit_fails_closed_on_rate_drift() -> None:
    def changed_runway(url: str) -> str:
        value = _official_documents(url)
        return value.replace("12 credits per second", "14 credits per second")

    result = audit_video_price_sources(changed_runway)

    assert result.hard_failures == result.warnings
    assert len(result.hard_failures) == 1
    assert result.hard_failures[0].startswith("runway:")


def test_video_price_audit_keeps_last_known_rate_on_source_outage() -> None:
    def ltx_unavailable(url: str) -> str:
        if url == LTX_PRICING_URL:
            raise TimeoutError("docs timeout")
        return _official_documents(url)

    result = audit_video_price_sources(ltx_unavailable)

    assert len(result.warnings) == 1
    assert result.warnings[0].startswith("ltx:")
    assert result.hard_failures == ()


def test_video_price_audit_retries_transient_kling_ssr_failure() -> None:
    attempts = 0

    def transient_kling(url: str) -> str:
        nonlocal attempts
        if url == KLING_CREDITS_POLICY_URL:
            attempts += 1
            if attempts == 1:
                return "loading"
        return _official_documents(url)

    result = audit_video_price_sources(transient_kling)

    assert attempts == 2
    assert result.warnings == ()
    assert result.hard_failures == ()


@pytest.mark.parametrize("empty_attempts", [1, 2])
def test_kling_empty_guide_uses_existing_bounded_retry(empty_attempts: int) -> None:
    attempts = 0

    def incomplete_guide(url: str) -> str:
        nonlocal attempts
        if url == KLING_VIDEO_GUIDE_URL:
            attempts += 1
            if attempts <= empty_attempts:
                return "<html><body>Kling VIDEO 3.0 Model User Guide</body></html>"
        return _official_documents(url)

    result = audit_video_price_sources(incomplete_guide)

    assert attempts == empty_attempts + 1
    assert result.warnings == ()
    assert result.hard_failures == ()
    assert len(result.info) == 3


@pytest.mark.parametrize("later_timeout", [False, True])
def test_kling_missing_guide_rates_still_block_publication(later_timeout: bool) -> None:
    attempts = 0

    def missing_guide(url: str) -> str:
        nonlocal attempts
        if url == KLING_VIDEO_GUIDE_URL:
            attempts += 1
            if later_timeout and attempts > 1:
                raise TimeoutError("guide unavailable")
            return "<html><body>Loading</body></html>"
        return _official_documents(url)

    result = audit_video_price_sources(missing_guide)

    assert attempts == 3
    assert len(result.hard_failures) == 1
    assert result.hard_failures == result.warnings
    assert result.hard_failures[0].startswith("kling:")
    assert len(result.info) == 2


@pytest.mark.parametrize("empty_first", [False, True])
@pytest.mark.parametrize("changed_guide", ["0 Credits/s", "6 Credits/s 8 Credits/s 9 Credits/s 14 Credits/s"])
def test_kling_observed_rate_drift_is_not_retried(
    empty_first: bool, changed_guide: str,
) -> None:
    attempts = 0

    def changed_rates(url: str) -> str:
        nonlocal attempts
        if url == KLING_VIDEO_GUIDE_URL:
            attempts += 1
            if empty_first and attempts == 1:
                return "Loading"
            return changed_guide if attempts == int(empty_first) + 1 else KLING_GUIDE
        return _official_documents(url)

    result = audit_video_price_sources(changed_rates)

    assert attempts == int(empty_first) + 1
    assert len(result.hard_failures) == 1
    assert result.hard_failures == result.warnings
    assert "does not match" in result.hard_failures[0]


def test_kling_credit_drift_cannot_be_hidden_by_empty_guide() -> None:
    policy_attempts = 0

    def changed_policy(url: str) -> str:
        nonlocal policy_attempts
        if url == KLING_CREDITS_POLICY_URL:
            policy_attempts += 1
            return KLING_POLICY.replace("66", "72") if policy_attempts == 1 else KLING_POLICY
        if url == KLING_VIDEO_GUIDE_URL and policy_attempts == 1:
            return "Loading"
        return _official_documents(url)

    result = audit_video_price_sources(changed_policy)

    assert policy_attempts == 1
    assert len(result.hard_failures) == 1
    assert result.hard_failures == result.warnings
    assert "does not match" in result.hard_failures[0]


def test_a_provider_with_nothing_on_sale_is_not_asked() -> None:
    asked: list[str] = []

    def fetch(url: str) -> str:
        asked.append(url)
        return _official_documents(url)

    result = audit_video_price_sources(fetch, on_sale={"ltx", "runway", "venice"})
    assert not result.warnings
    assert asked == [LTX_PRICING_URL, RUNWAY_PRICING_URL]
