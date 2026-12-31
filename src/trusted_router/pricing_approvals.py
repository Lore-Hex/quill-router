"""Reviewed, dated price transitions shared by every pricing spike gate."""

from datetime import UTC, date, datetime
from decimal import Decimal

# Google's Standard TTS tariff: https://ai.google.dev/gemini-api/docs/pricing
# Rates are microdollars per million tokens, ordered (input, output). Match
# the complete route and both complete pairs, never individual dimensions.
_GEMINI_TTS_EFFECTIVE_ON = date(2027, 1, 1)
_GEMINI_TTS_TRANSITIONS = {
    "google/gemini-3.8-flash-tts [google-ai-studio:google-ai-studio:gemini-3.8-flash-tts]": (
        (500_000, 9_000_000), (1_000_000, 18_000_000),
    ),
    "google/gemini-3.8-flash-lite-tts [google-ai-studio:google-ai-studio:gemini-3.8-flash-lite-tts]": (
        (500_000, 6_000_000), (1_000_000, 12_000_000),
    ),
}

# Google's Standard Gemini 4 introduction ends November 30, 2026, on both
# official pricing pages. These exact routes and complete tariffs only.
#
# The spike gate compares two route spellings of the same endpoint: the
# provider manifest's "[slug:slug:native-id]" and the published snapshot's
# "[slug:tag:model-id]" (Vertex's snapshot tag is "google-vertex/global").
# Approving only the manifest spelling left the snapshot routes failing, so
# every hourly refresh from 2026-12-01 held both Google providers at the
# introductory $2 / $10. Both spellings are listed; neither widens the tariff.
_GEMINI_4_EFFECTIVE_ON = date(2026, 12, 1)
_GEMINI_4_STANDARD = ((2_000_000, 10_000_000), (4_000_000, 20_000_000))
_GEMINI_4_CACHED_INPUT = ((100_000, 0), (200_000, 0))
_GEMINI_4_TRANSITIONS = {
    **{
        f"google/gemini-4-{model} [{provider}:{provider}:gemini-4-{model}]{suffix}": pair
        for model in ("argon", "carbon")
        for provider in ("google-ai-studio", "google-vertex")
        for suffix, pair in (
            ("", _GEMINI_4_STANDARD),
            (" cached-input", _GEMINI_4_CACHED_INPUT),
        )
    },
    **{
        f"google/gemini-4-{model} [{provider}:{tag}:google/gemini-4-{model}]": _GEMINI_4_STANDARD
        for model in ("argon", "carbon")
        for provider, tag in (
            ("google-ai-studio", "google-ai-studio"),
            ("google-vertex", "google-vertex/global"),
        )
    },
}

# Google's Standard Gemini Robotics ER 2 Preview introduction ends December 31,
# 2026 (https://ai.google.dev/gemini-api/docs/pricing#gemini-robotics-er-2).
_GEMINI_ROBOTICS_ER_2_EFFECTIVE_ON = date(2027, 1, 1)
_GEMINI_ROBOTICS_ER_2_ROUTE = (
    "google/gemini-robotics-er-2-preview"
    " [google-ai-studio:google-ai-studio:gemini-robotics-er-2-preview]"
)
_GEMINI_ROBOTICS_ER_2_TRANSITIONS = {
    _GEMINI_ROBOTICS_ER_2_ROUTE: ((1_000_000, 5_000_000), (2_000_000, 10_000_000)),
    _GEMINI_ROBOTICS_ER_2_ROUTE + " cached-input": ((100_000, 0), (200_000, 0)),
}

# https://decisionmodels.io/pricing, verified 2026-10-12: existing accounts
# retain the old Pro rate until November 12. Scope approval to the full pair,
# both regional identities, and the native alias/version actually tested.
_DECISION_PRO_EFFECTIVE_ON = date(2026, 11, 12)
_DECISION_PRO_TRANSITIONS = {
    f"{slug}/{model} [{slug}:{slug}:{model}]": ((before, 0), (after, 0))
    for slug, before, after in (
        ("decisionmodelsio", 38_000, 80_000),
        ("decisionmodelsio-eu", 40_000, 84_000),
    )
    for model in ("s1-pro", "s1-pro-2")
}

# Engy's December 17, 2026 notice: DeepSeek V4 Flash 0731 doubles at
# 2026-12-25 00:00 UTC. The snapshot and the manifest spell this route alike.
_ENGY_FLASH_0731_EFFECTIVE_ON = date(2026, 12, 25)
_ENGY_FLASH_0731_ROUTE = "deepseek/deepseek-v4-flash-0731 [engy:engy:deepseek-v4-flash-0731]"
_ENGY_FLASH_0731_TRANSITIONS = {
    _ENGY_FLASH_0731_ROUTE: ((45_000, 90_000), (90_000, 180_000)),
    _ENGY_FLASH_0731_ROUTE + " cached-input": ((9_000, 0), (18_000, 0)),
}

# Subquadratic's 50% off launch sale runs until 2027-01-03 17:00 PST
# (2027-01-04 01:00 UTC), when all three routes double to list price.
# Approve from launch day onward so an early switch on models.md or the
# scheduled deadline switch both publish without being held at half cost.
# https://docs.subq.ai/markdown/using-the-api/models.md
_SUBQ_SALE_END_EFFECTIVE_ON = date(2026, 12, 25)
_SUBQ_TRANSITIONS = {
    **{
        f"subquadratic/{native} [subquadratic:subquadratic:{native}]{suffix}": pair
        for native in ("subq-savant-1.4", "subq-savant-1.5")
        for suffix, pair in (
            ("", ((50_000, 250_000), (100_000, 500_000))),
            (" cached-input", ((5_000, 0), (10_000, 0))),
        )
    },
    "subquadratic/subq-snap-1.3 [subquadratic:subquadratic:subq-snap-1.3]": (
        (20_000, 0), (40_000, 0),
    ),
}

# Zro's December 30, 2026 notice: Abyss 1 costs three times as much from
# 2027-01-01 00:00 UTC on an account without a subscription, as ours is.
_ZRO_ABYSS_1_EFFECTIVE_ON = date(2027, 1, 1)
_ZRO_ABYSS_1_ROUTE = "zro/abyss1 [zro:zro:abyss1]"
_ZRO_ABYSS_1_TRANSITIONS = {
    _ZRO_ABYSS_1_ROUTE: ((300_000, 1_100_000), (900_000, 3_300_000)),
    _ZRO_ABYSS_1_ROUTE + " cached-input": ((10_000, 0), (30_000, 0)),
}


def approved_dated_price_transition(
    route: str,
    before: tuple[int | Decimal, int | Decimal],
    after: tuple[int | Decimal, int | Decimal],
    *,
    today: date | None = None,
) -> bool:
    """Approve only the reviewed full tariff from its UTC cutover onward.

    There is no upper date bound: a refresh that missed the cutover must still
    catch up. A subsequent doubling or partial transition remains unapproved.
    """
    today = today or datetime.now(UTC).date()
    return (
        today >= _GEMINI_TTS_EFFECTIVE_ON
        and (before, after) == _GEMINI_TTS_TRANSITIONS.get(route)
    ) or (
        today >= _DECISION_PRO_EFFECTIVE_ON
        and (before, after) == _DECISION_PRO_TRANSITIONS.get(route)
    ) or (
        today >= _GEMINI_4_EFFECTIVE_ON
        and (before, after) == _GEMINI_4_TRANSITIONS.get(route)
    ) or (
        today >= _GEMINI_ROBOTICS_ER_2_EFFECTIVE_ON
        and (before, after) == _GEMINI_ROBOTICS_ER_2_TRANSITIONS.get(route)
    ) or (
        today >= _ENGY_FLASH_0731_EFFECTIVE_ON
        and (before, after) == _ENGY_FLASH_0731_TRANSITIONS.get(route)
    ) or (
        today >= _SUBQ_SALE_END_EFFECTIVE_ON
        and (before, after) == _SUBQ_TRANSITIONS.get(route)
    ) or (
        today >= _ZRO_ABYSS_1_EFFECTIVE_ON
        and (before, after) == _ZRO_ABYSS_1_TRANSITIONS.get(route)
    )
