"""Shared fail-closed policy for authenticated provider catalog manifests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from trusted_router.pricing import provider_manifest_price_profile_is_valid
from trusted_router.provider_contracts import (
    DECISION_MODELS_PROVIDERS,
    DEEPINFRA_DECISIONS,
    DEEPSEEK_FLASH_1214,
    KEV_DECISION,
    KEV_NATIVE,
    NEAR_SAGE2,
    NEMOTRON_DECISION,
    ONTON_NEURAL,
    SOLAR_DECISIONS,
    SUBQ_SNAP_1_3,
    SUBQ_SNAP_NATIVE,
    TINFOIL_DECISIONS,
    baseten_systemone_model_reviewed,
    decision_models_id,
    decision_models_sells_text_alone,
)

# Every provider whose live scraper can fall back to a committed manifest is
# quarantined independently when that manifest ages out. All of them have CI
# discovery access through the hourly refresh; the age limit is provider-scoped
# stale-price containment for the hours that discovery fails.
EXPIRING_PROVIDER_MANIFEST_SLUGS = frozenset(
    {
        "abliterate",
        "abliteration",
        "meta",
        "aion-labs",
        "akashml",
        "arcee",
        "perceptron-inc",
        "mancer",
        "maple",
        "nextbit",
        "nextbit-eu",
        "reka",
        "sail-research",
        "sambanova",
        "streamlake",
        "upstage",
        "bfl",
        "decart",
        "fal",
        "io-net",
        "tencent",
        "krea",
        "perplexity",
        "scaleway",
        "regolo",
        "lyceum",
        "amazon-bedrock",
        "greenference",
        "hixtube",
        "muna",
        "negbeta",
        "general-reasoning",
        "onton",
        "particle",
        "primalabs",
        "liquid",
        "lyber",
        "doubleword",
        "hetzner",
        "lithosai",
        "heabsy",
        "lebrel",
        "openuncensored",
        "refuseless",
        "river",
        "subquadratic",
        "coralbricks",
        "boundless",
        "zro",
        "byteplus",
        "privatemode",
        "featherless",
        "sakana",
        "jina",
        "near-ai",
        "confidential-ai",
        "scaledown",
        "nvidia-nim",
        "wandb",
        "nscale",
        "recraft",
        "relace",
        "stepfun",
        "decisionmodelsio",
        "decisionmodelsio-eu",
    }
)
# Only these offers need a row deadline, not their entire provider. This
# includes the dated release mapped to DeepSeek's rolling Flash tariff.
ROW_ONLY_PRICE_DEADLINES = {
    "deepinfra": frozenset(DEEPINFRA_DECISIONS),
    "siliconflow": frozenset({KEV_DECISION}),
    "deepseek": frozenset({DEEPSEEK_FLASH_1214}),
}
PROVIDER_MANIFEST_MAX_AGE_DAYS = 14
EXPIRED_PROVIDER_MANIFEST = datetime.min.replace(tzinfo=UTC)
# SubQ's 50% off launch sale runs until 2027-01-03 17:00 PST (UTC-8), read on
# https://subq.ai/pricing on 2026-12-28. Its first end was 2026-12-27 23:59 PST,
# which docs.subq.ai still showed after SubQ had extended the sale.
SUBQ_SALE_ENDS_AT = datetime(2027, 1, 4, 1, 0, tzinfo=UTC)
# Zro's notice of 2026-12-30: from this time Abyss 1 costs three times as much on
# an account that pays by top-up and has no subscription, as ours does.
ZRO_ABYSS_1_PRICE_ENDS_AT = datetime(2027, 1, 1, tzinfo=UTC)
# These sales end by themselves: the provider's reader has this end and the
# price that follows, and the price change has its approval. Every other end
# date, a later one of the same provider too, needs a person first (a review
# date of ours, a promotion whose next price is not approved), so it is
# reported ahead of time.
SELF_RENEWING_SALE_ENDS = {"subquadratic": SUBQ_SALE_ENDS_AT, "zro": ZRO_ABYSS_1_PRICE_ENDS_AT}
_SUBQ_SAVANT_IDS = frozenset({
    "subquadratic/subq-savant-1.4",
    "subquadratic/subq-savant-1.5",
})
# The price refresh holds one listed route the provider has refused to serve
# for hours (scripts/pricing/unserved_route_holds.py) and lifts it on expiry.
UNSERVED_ROUTE_HOLD_REASON = "provider-route-unserved"
# When that hold was placed; it expires unserved_hold_hours(count) later. Only meaningful while
# the row carries UNSERVED_ROUTE_HOLD_REASON.
UNSERVED_ROUTE_HELD_AT_FIELD = "unserved_held_at"
# Which hold of a repeat episode this is (1 = first). Each re-hold within the
# re-qualify window doubles the hold length, so the count stays on the row
# after the hold lifts, together with when it lifted, and is cleared once the
# route has stayed out of the hold for the whole window.
UNSERVED_ROUTE_HOLD_COUNT_FIELD = "unserved_hold_count"
UNSERVED_ROUTE_LIFTED_AT_FIELD = "unserved_lifted_at"
# The row's routability when the hold was placed, so the lift restores it
# exactly: `routable` as an explicit bool, never popped (an absent key reads as
# routable in the catalog, but some manifests pin an explicit `true`), and the
# prior `routable_reason` when the row was not routable. Only meaningful while
# the row carries UNSERVED_ROUTE_HOLD_REASON; the lift removes both.
UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD = "unserved_prior_routable"
UNSERVED_ROUTE_PRIOR_REASON_FIELD = "unserved_prior_routable_reason"
_CANARY_QUARANTINE_REASONS = frozenset({
    "provider-canary-failed", "upstream-usage-unavailable", "upstream-output-limit-unenforced",
    UNSERVED_ROUTE_HOLD_REASON,
})
DECISION_CONTRACT_HOLDS = frozenset({
    "decision-fixed-questions-unsupported",
    "decision-model-namespace-unsupported",
    "decision-image-pricing-unsupported",
    "decision-image-contract-unsupported",
})


def _subq_sale_deadline_is_valid(row: dict[str, Any]) -> bool:
    """A SubQ 50%-off sale row must carry a row deadline no later than SUBQ_SALE_ENDS_AT."""
    raw = row.get("pricing_valid_until")
    if not isinstance(raw, str):
        return False
    deadline = _pricing_deadline(raw)
    return deadline != EXPIRED_PROVIDER_MANIFEST and deadline <= SUBQ_SALE_ENDS_AT


def _is_subq_savant_sale_row(row: dict[str, Any]) -> bool:
    if row.get("id") not in _SUBQ_SAVANT_IDS:
        return False
    prompt = row.get("input_token_price_per_m")
    completion = row.get("output_token_price_per_m")
    cached = row.get("cached_input_token_price_per_m")
    return (
        (type(prompt) is int and prompt < 100_000)
        or (type(completion) is int and completion < 500_000)
        or (type(cached) is int and cached < 10_000)
    )


def is_subq_sale_row(row: dict[str, Any]) -> bool:
    """Whether a SubQ manifest row is priced below list (the 50%-off launch sale)."""
    return _is_subq_savant_sale_row(row) or (
        row.get("id") == SUBQ_SNAP_1_3
        and type(row.get("input_token_price_per_m")) is int
        and row["input_token_price_per_m"] < 40_000
    )


def decision_manifest_price_is_valid(row: dict[str, Any]) -> bool:
    """Only Rune's measured input can include provider-reported cache reads."""
    model_id = row.get("id")
    prompt = row.get("input_token_price_per_m")
    completion = row.get("output_token_price_per_m")
    hold = row.get("decision_contract_hold")
    image_price = row.get("decision_image_input_price_per_m")
    rune = model_id == "fireworks/rune" and row.get("upstream_id") == "accounts/fireworks/models/rune"
    cached = row.get("cached_input_token_price_per_m")
    return (
        isinstance(model_id, str)
        and (
            (model_id.partition("/")[0] in DECISION_MODELS_PROVIDERS
                and model_id == decision_models_id(model_id.partition("/")[0], row.get("upstream_id"))
                and (row.get("routable") is False or (
                    row.get("input_modalities") == ["text"] and decision_models_sells_text_alone(row["upstream_id"]))))
            or rune
            or (model_id == NEAR_SAGE2 and row.get("upstream_id") == NEAR_SAGE2
                and row.get("input_modalities") == ["text"] and row.get("output_modalities") == ["decision"]
                and row.get("context_length") == 32768 and row.get("confidential_compute") is False
                and row.get("pricing_source") == "https://cloud-api.near.ai/v1/model/levanto%2Fsage2"
                and prompt == 100_000 and row.get("provider_output_price_per_m") == 1_000_000)
            or (model_id in TINFOIL_DECISIONS and row.get("upstream_id") == model_id.removeprefix("tinfoil/")
                and row.get("hugging_face_id") == TINFOIL_DECISIONS[model_id]
                and row.get("context_length") == 32_768 and image_price is None
                and not row.get("fixed_request_price_microdollars")
                and row.get("input_modalities") == ["text"] and row.get("output_modalities") == ["decision"])
            or (model_id == "cloudflare/clef-flash" and row.get("upstream_id") == "clef-flash")
            or (model_id in {"cloudflare/clef-2", "cloudflare/clef", "cloudflare/clef-omni"}
                and row.get("upstream_id") == "@cf/" + model_id)
            or (model_id == "google/gemini-decision-1" and row.get("upstream_id") == "gemini-decision-1")
            or (model_id == "microsoft/microsoft-decision-1.1" and row.get("upstream_id") == "tr-decision-1-1"
                and row.get("azure_model_name") == "Microsoft-Decision-1.1" and row.get("azure_model_version") == "1"
                and row.get("azure_model_format") == "Microsoft" and row.get("azure_deployment_sku") == "GlobalStandard")
            or (row.get("upstream_id") == model_id and baseten_systemone_model_reviewed(model_id, model_id))
            or (model_id in DEEPINFRA_DECISIONS and row.get("upstream_id") == DEEPINFRA_DECISIONS[model_id]
                and isinstance(row.get("pricing_valid_until"), str)
                and (model_id != NEMOTRON_DECISION or (
                    row.get("pricing_source") == "https://api.deepinfra.com/models/list"
                    and row.get("context_length") == 131072 and prompt == 42_000
                    and row.get("input_modalities") == ["text"] and row.get("output_modalities") == ["decision"]
                )))
            or (model_id in SOLAR_DECISIONS and row.get("upstream_id") == model_id.removeprefix("upstage/")
                and row.get("pricing_source") == f"https://console.upstage.ai/docs/models/{row['upstream_id']}")
            or (model_id == KEV_DECISION and row.get("upstream_id") == KEV_NATIVE
                and isinstance(row.get("pricing_valid_until"), str)
                and row.get("pricing_source") == "https://www.siliconflow.com/models/kev-4b")
            or (model_id == SUBQ_SNAP_1_3 and row.get("upstream_id") == SUBQ_SNAP_NATIVE
                and row.get("input_modalities") == ["text"] and row.get("output_modalities") == ["decision"]
                and row.get("context_length") == 393_216
                and row.get("pricing_source") == "https://docs.subq.ai/markdown/using-the-api/models.md"
                and (prompt == 40_000 or (prompt == 20_000 and _subq_sale_deadline_is_valid(row))))
        )
        and (
            hold is None
            or (isinstance(hold, str) and hold in DECISION_CONTRACT_HOLDS and row.get("routable") is False)
        )
        and (image_price is None or (type(image_price) is int and image_price > 0 and row.get("routable") is False))
        and row.get("model_type") == "decision"
        and row.get("endpoints") == ["decide"]
        and type(prompt) is int
        and prompt > 0
        and type(completion) is int
        and completion == 0
        and "price_tiers" not in row
        and ((type(cached) is int and 0 < cached < prompt) if rune else "cached_input_token_price_per_m" not in row)
    )


def request_billed_speech_price_is_valid(row: dict[str, Any]) -> bool:
    if row.get("model_type") == "music":
        from trusted_router import tencent_media

        return (
            row.get("id") == tencent_media.MUREKA and row.get("upstream_id") == "mureka-music-v9.5"
            and row.get("endpoints") == ["audio/music"] and row.get("billing_unit") == "request"
            and type(row.get("fixed_request_price_microdollars")) is int
            and row["fixed_request_price_microdollars"] == tencent_media.INSTRUMENTAL_MICROS
            and not {"input_token_price_per_m", "output_token_price_per_m", "cached_input_token_price_per_m", "price_tiers"}.intersection(row)
        )
    return (
        row.get("model_type") == "tts"
        and row.get("endpoints") == ["audio/speech"]
        and row.get("billing_unit") == "request"
        and type(row.get("fixed_request_price_microdollars")) is int
        and row["fixed_request_price_microdollars"] > 0
        and not {"input_token_price_per_m", "output_token_price_per_m", "cached_input_token_price_per_m", "price_tiers"}.intersection(row)
    )


def request_billed_transcription_price_is_valid(row: dict[str, Any]) -> bool:
    if row.get("model_type") != "audio" or row.get("endpoints") != ["audio/transcriptions"]:
        return False
    if row.get("billing_unit") == "tokens":
        return provider_manifest_price_profile_is_valid(row) and not {
            "fixed_request_price_microdollars", "audio_minute_price_microdollars",
        }.intersection(row)
    unit_field = {
        "request": "fixed_request_price_microdollars",
        "audio_minute": "audio_minute_price_microdollars",
    }.get(str(row.get("billing_unit")))
    if unit_field is None:
        return False
    return (
        type(row.get(unit_field)) is int
        and row[unit_field] > 0
        and not {"input_token_price_per_m", "output_token_price_per_m", "cached_input_token_price_per_m", "price_tiers"}.intersection(row)
        and not ({"fixed_request_price_microdollars", "audio_minute_price_microdollars"} - {unit_field}).intersection(row)
    )


def onton_intro_price_is_valid(row: dict[str, Any]) -> bool:
    """Only the reviewed Neural tariff may have two explicit zero rates."""
    return (
        row.get("id") == row.get("upstream_id") == ONTON_NEURAL
        and row.get("model_type") == "chat"
        and row.get("billing_unit", "tokens") == "tokens"
        and all(type(row.get(field)) is int and row[field] == 0 for field in (
            "input_token_price_per_m", "output_token_price_per_m",
        ))
        and not {"price_tiers", "cached_input_token_price_per_m", "fixed_request_price_microdollars"}.intersection(row)
    )


def _provider_manifest_row_price_is_valid(row: dict[str, Any], *, provider_slug: str = "") -> bool:
    if provider_slug == "onton":
        return onton_intro_price_is_valid(row)
    model_type = row.get("model_type") or "chat"
    try:
        if model_type == "chat":
            return (
                provider_manifest_price_profile_is_valid(row)
                and (not _is_subq_savant_sale_row(row) or _subq_sale_deadline_is_valid(row))
            )
        if model_type == "decision":
            return decision_manifest_price_is_valid(row)
        if model_type in {"tts", "music"}:
            return request_billed_speech_price_is_valid(row)
        if model_type == "audio":
            return request_billed_transcription_price_is_valid(row)
        if model_type == "image":
            if row.get("billing_unit") == "output_tokens":
                from trusted_router import tencent_media

                return (
                    row.get("id") in tencent_media.IMAGE and row.get("endpoints") == ["images"]
                    and row["id"] == f"tencent/{row.get('upstream_id')}"
                    and type(row.get("input_token_price_per_m")) is int and row["input_token_price_per_m"] == 0
                    and type(row.get("output_token_price_per_m")) is int and row["output_token_price_per_m"] == tencent_media.RATE
                    and "price_tiers" not in row and "fixed_output_price_microdollars" not in row
                )
            fixed = row.get("fixed_output_price_microdollars")
            return (
                isinstance(fixed, dict)
                and bool(fixed)
                and all(int(value) > 0 for value in fixed.values())
            )
        if model_type == "video":
            if row.get("billing_unit") == "output_tokens":
                return (
                    type(row.get("input_token_price_per_m")) is int
                    and row["input_token_price_per_m"] == 0
                    and type(row.get("output_token_price_per_m")) is int
                    and row["output_token_price_per_m"] > 0
                    and row.get("endpoints") == ["videos"]
                    and "price_tiers" not in row
                )
            return int(row.get("fixed_output_price_per_second_microdollars") or 0) > 0
        if model_type == "rerank":
            return (
                row.get("endpoints") == ["rerank"]
                and type(row.get("input_token_price_per_m")) is int
                and row["input_token_price_per_m"] > 0
                and type(row.get("output_token_price_per_m")) is int
                and row["output_token_price_per_m"] == 0
                and row.get("billing_unit", "tokens") == "tokens"
                and not {"price_tiers", "cached_input_token_price_per_m",
                         "fixed_request_price_microdollars"}.intersection(row)
            )
        if model_type == "embedding":
            prompt = int(row.get("input_token_price_per_m") or 0)
            completion = int(row.get("output_token_price_per_m") or 0)
            return prompt > 0 and completion == 0
    except (TypeError, ValueError):
        return False
    return False


def provider_manifest_row_price_is_valid(row: dict[str, Any]) -> bool:
    """Whether a manifest row carries a complete price for its model type."""
    return _provider_manifest_row_price_is_valid(row)


def _pricing_deadline(value: Any) -> datetime:
    """Parse a published price deadline; anything not timezone-aware ISO is expired."""
    try:
        deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return EXPIRED_PROVIDER_MANIFEST
    if deadline.tzinfo is None:
        return EXPIRED_PROVIDER_MANIFEST
    return deadline.astimezone(UTC)


def provider_manifest_row_pricing_deadlines(provider_slug: str, raw: Any) -> dict[str, datetime]:
    """Each row's own published price deadline, keyed by model ID.

    A row-level ``pricing_valid_until`` (for example one model's promotional
    price) ends only that model's routes, not the provider's. A null value
    means no row deadline; any other value that is not a timezone-aware ISO
    instant expires that row (fail closed).
    """

    scoped_ids = ROW_ONLY_PRICE_DEADLINES.get(provider_slug)
    if (provider_slug not in EXPIRING_PROVIDER_MANIFEST_SLUGS and scoped_ids is None) or not isinstance(raw, dict):
        return {}
    rows = raw.get("models")
    if not isinstance(rows, list):
        return {}
    deadlines: dict[str, datetime] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = row.get("id")
        if isinstance(model_id, str) and model_id:
            if scoped_ids is not None:
                if model_id not in scoped_ids:
                    continue
            elif row.get("pricing_valid_until") is None:
                if provider_slug == "subquadratic" and is_subq_sale_row(row):
                    deadlines[model_id] = EXPIRED_PROVIDER_MANIFEST
                continue
            deadline = _pricing_deadline(row.get("pricing_valid_until"))
            if provider_slug == "subquadratic" and is_subq_sale_row(row) and deadline > SUBQ_SALE_ENDS_AT:
                deadline = EXPIRED_PROVIDER_MANIFEST
            deadlines[model_id] = min(deadlines.get(model_id, deadline), deadline)
    return deadlines


def _provider_manifest_generated_deadline(raw: dict[str, Any], max_age_days: int) -> datetime:
    generated_at = raw.get("generated_at")
    if not isinstance(generated_at, str):
        return EXPIRED_PROVIDER_MANIFEST
    try:
        generated = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError:
        return EXPIRED_PROVIDER_MANIFEST
    if generated.tzinfo is None:
        return EXPIRED_PROVIDER_MANIFEST
    deadline = generated.astimezone(UTC) + timedelta(days=max_age_days)
    # A published promotion may end before the ordinary stale-manifest limit.
    # A row-level deadline ends only that row's routes; see
    # provider_manifest_row_pricing_deadlines.
    if "pricing_valid_until" in raw:
        deadline = min(deadline, _pricing_deadline(raw["pricing_valid_until"]))
    return deadline


def provider_manifest_valid_until(
    provider_slug: str,
    raw: Any,
    *,
    max_age_days: int = PROVIDER_MANIFEST_MAX_AGE_DAYS,
) -> datetime | None:
    """Return the shared runtime and audit deadline for a provider manifest."""

    if provider_slug not in EXPIRING_PROVIDER_MANIFEST_SLUGS:
        return None
    if not isinstance(raw, dict):
        return EXPIRED_PROVIDER_MANIFEST
    rows = raw.get("models")
    if not isinstance(rows, list) or not rows:
        return EXPIRED_PROVIDER_MANIFEST
    usable_rows = 0
    for row in rows:
        if not isinstance(row, dict):
            return EXPIRED_PROVIDER_MANIFEST
        if not row.get("routable", True):
            continue
        model_id = row.get("id")
        if not isinstance(model_id, str) or not model_id:
            return EXPIRED_PROVIDER_MANIFEST
        if not _provider_manifest_row_price_is_valid(row, provider_slug=provider_slug):
            return EXPIRED_PROVIDER_MANIFEST
        usable_rows += 1
    if usable_rows == 0:
        return EXPIRED_PROVIDER_MANIFEST
    return _provider_manifest_generated_deadline(raw, max_age_days)


def provider_manifest_canary_quarantine_valid_until(
    provider_slug: str,
    raw: Any,
    *,
    max_age_days: int = PROVIDER_MANIFEST_MAX_AGE_DAYS,
) -> datetime | None:
    """Return the deadline for a fresh manifest whose routes all failed canaries.

    This does not make any route usable. It lets audits distinguish an explicit,
    fail-closed provider quarantine from malformed or unpriced route metadata.
    """

    if provider_slug not in EXPIRING_PROVIDER_MANIFEST_SLUGS:
        return None
    if not isinstance(raw, dict):
        return EXPIRED_PROVIDER_MANIFEST
    rows = raw.get("models")
    if not isinstance(rows, list) or not rows:
        return EXPIRED_PROVIDER_MANIFEST
    for row in rows:
        if not isinstance(row, dict):
            return EXPIRED_PROVIDER_MANIFEST
        if row.get("routable") is not False:
            return EXPIRED_PROVIDER_MANIFEST
        allowed_reasons = _CANARY_QUARANTINE_REASONS
        if provider_slug in {"decisionmodelsio", "decisionmodelsio-eu"}:
            allowed_reasons |= DECISION_CONTRACT_HOLDS
        if row.get("routable_reason") not in allowed_reasons:
            return EXPIRED_PROVIDER_MANIFEST
        model_id = row.get("id")
        if not isinstance(model_id, str) or not model_id:
            return EXPIRED_PROVIDER_MANIFEST
        if not _provider_manifest_row_price_is_valid(row, provider_slug=provider_slug):
            return EXPIRED_PROVIDER_MANIFEST
    return _provider_manifest_generated_deadline(raw, max_age_days)

# What the provider's page of retirement dates said when it was last read, in its
# manifest: {"read_at": time, "models": {upstream ID: {"on": date or null,
# "replacements": [upstream ID]}}} (see listed_retirements).
RETIREMENT_PAGE = "retirement_page"
