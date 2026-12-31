"""Shared writers for committed provider-pricing manifests."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts.pricing.base import (
    ModelPrice,
    PriceTier,
    ProviderPricingResult,
    guard_manifest_prune,
    reconcile_manifest_tombstones,
)
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.provider_manifest_policy import (
    UNSERVED_ROUTE_HELD_AT_FIELD,
    UNSERVED_ROUTE_HOLD_REASON,
    request_billed_speech_price_is_valid,
    request_billed_transcription_price_is_valid,
)

# A live route leaves sale only after this many refreshes in a row in which its
# test request failed. Providers have slow moments all the time: of 80 NVIDIA
# routes one failed test took off sale in eight days, half passed the next hour.
CANARY_FAILURES_BEFORE_HOLD = 3
CANARY_FAILED_REASON = "provider-canary-failed"
# How many refreshes in a row a live row has failed so far; absent when none.
CANARY_FAILURES_FIELD = "canary_failures"


def guard_fixed_output_prices(
    manifest_path: Path,
    discovered_rows: dict[str, dict[str, Any]],
) -> None:
    """Reject fixed provider price changes until the billing contract deploys.

    Fixed media prices are enforced independently inside the enclave, while
    fixed request fees are part of the selected endpoint's control-plane
    contract. The hourly refresh verifies both but cannot silently publish a
    new charge before the matching billing change is reviewed and deployed.
    """

    if not manifest_path.exists():
        return
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    rows = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError(f"{manifest_path.name} has no models list")
    old_by_id = {
        str(row.get("id")): row
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    fixed_fields = (
        "fixed_request_price_microdollars",
        "fixed_output_price_microdollars",
        "fixed_output_price_per_second_microdollars",
        "fixed_output_price_per_second_microdollars_by_resolution",
    )
    changes: list[str] = []
    for model_id, discovered in discovered_rows.items():
        old = old_by_id.get(model_id)
        if old is None:
            continue
        for field in fixed_fields:
            if field not in discovered or field not in old:
                continue
            if discovered[field] != old[field]:
                changes.append(f"{model_id}.{field}: {old[field]!r} -> {discovered[field]!r}")
    if changes:
        raise RuntimeError(
            "fixed provider price changed; review and deploy billing contract first: "
            + "; ".join(changes)
        )


def write_embedding_provider_manifest(
    result: ProviderPricingResult,
    *,
    manifest_path: Path,
    required_model_ids: frozenset[str],
    rerank_model_ids: frozenset[str] = frozenset(),
) -> list[str]:
    """Update input-only embedding prices in a provider manifest.

    Provider parsers use the normal ``ModelPrice`` contract, where embeddings
    carry a zero completion price. Keeping this writer shared prevents each
    embedding provider from inventing a subtly different manifest format.
    """
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    rows = raw.get("models")
    if not isinstance(rows, list):
        raise RuntimeError(f"{result.slug} manifest has no models list")

    existing_ids = {row.get("id") for row in rows if isinstance(row, dict)}
    for model_id in sorted(rerank_model_ids - existing_ids):
        rows.append({
            "id": model_id,
            "upstream_id": model_id.split("/", 1)[1],
            "display_name": model_id.split("/", 1)[1],
            "model_type": "rerank",
            "endpoints": ["rerank"],
            "input_modalities": ["text"],
            "output_modalities": ["scores"],
        })
    updated: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("model_type") not in {"embedding", "rerank"}:
            continue
        model_id = row.get("id")
        if not isinstance(model_id, str):
            continue
        price = result.prices.get(model_id)
        if price is None:
            if row.get("model_type") == "rerank":
                row["routable"] = False
                row["routable_reason"] = "price-unavailable"
            continue
        if row.get("model_type") == "rerank" and (
            price.prompt_micro_per_m <= 0 or price.tiers[0].prompt_cached_micro_per_m is not None
        ):
            raise RuntimeError(f"{result.slug} rerank price for {model_id} must be positive and uncached")
        if len(price.tiers) != 1 or price.completion_micro_per_m != 0:
            raise RuntimeError(
                f"{result.slug} embedding price for {model_id} must be single-tier and input-only"
            )
        row["input_token_price_per_m"] = price.prompt_micro_per_m
        row["output_token_price_per_m"] = 0
        row["pricing_source"] = result.fetched_url
        updated.append(model_id)

    missing = sorted(required_model_ids - set(updated))
    if missing:
        raise RuntimeError(f"{result.slug} manifest did not update required model(s): {missing}")

    if result.fetched_url:
        raw["pricing_source"] = result.fetched_url
    raw["generated_at"] = (
        datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    raw["model_count"] = len(rows)
    manifest_path.write_text(
        json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return [
        f"{result.slug}: refreshed provider_models/{manifest_path.name} "
        f"({len(updated)} priced rows)"
    ]


def write_discovered_embedding_manifest(
    result: ProviderPricingResult,
    *,
    manifest_path: Path,
    discovered_rows: dict[str, dict[str, Any]],
    source_url: str,
) -> list[str]:
    """Rebuild a dynamic input-only embedding manifest through the shared writer."""

    normalized: dict[str, dict[str, Any]] = {}
    for model_id, source in discovered_rows.items():
        price = result.prices.get(model_id)
        if price is None:
            continue
        if len(price.tiers) != 1 or price.completion_micro_per_m != 0:
            raise RuntimeError(
                f"{result.slug} embedding price for {model_id} must be single-tier and input-only"
            )
        row = dict(source)
        rerank = source.get("model_type") == "rerank"
        row.update(
            {
                "id": model_id,
                "model_type": "rerank" if rerank else "embedding",
                "endpoints": ["rerank"] if rerank else ["embeddings"],
                "output_modalities": ["scores"] if rerank else ["embeddings"],
            }
        )
        normalized[model_id] = row
    return write_discovered_chat_manifest(
        result,
        manifest_path=manifest_path,
        discovered_rows=normalized,
        source_url=source_url,
        pricing_source_url=source_url,
    )


def published_price(row: dict[str, Any]) -> ModelPrice | None:
    """The price that a manifest row states, if it states one."""
    tiers = row.get("price_tiers") or [row]
    if any(tier.get(field) is None for tier in tiers for field in ("input_token_price_per_m", "output_token_price_per_m")):
        return None
    return ModelPrice(tiers=[
        PriceTier(tier.get("max_prompt_tokens"), tier["input_token_price_per_m"], tier["output_token_price_per_m"],
                  tier.get("cached_input_token_price_per_m"))
        for tier in tiers
    ])


def published_prices(manifest_path: Path, *, on_sale: bool = False) -> dict[str, ModelPrice]:
    """The price that each committed row (``on_sale``: each routable one) states, by model."""
    if not manifest_path.exists():
        return {}
    rows = json.loads(manifest_path.read_text(encoding="utf-8")).get("models")
    return {
        row["id"]: price
        for row in (rows if isinstance(rows, list) else ())
        if isinstance(row, dict) and isinstance(row.get("id"), str)
        and not (on_sale and row.get("routable") is False)
        and (price := published_price(row)) is not None
    }


def _published_tiers(row: object, *, by_hand: bool) -> list[Any]:
    """The prices by prompt length of a manifest row, if it has any that new
    data may not replace unseen. A route coming back after being delisted takes
    the new price, as its old one may be stale."""
    tiers = row.get("price_tiers") if isinstance(row, dict) else None
    if not isinstance(tiers, list) or len(tiers) < 2:
        return []
    assert isinstance(row, dict)
    return tiers if by_hand or row.get("routable_reason") != "delisted-upstream" else []


def keep_lost_tiers(result: ProviderPricingResult, rows: list[Any], *, by_hand: bool = False) -> None:
    """Keep the published prices of a model that has more prices by prompt
    length in the manifest's rows than in the fresh result.

    What is left of the tiers under-bills every long prompt, and a redesigned
    page or half an answer looks just like a price change. None of the
    providers dropped a tier in the five weeks to 2026-12-25, so a person looks
    at the first one that does. The fresh result itself takes the old price: the
    manifest and the snapshot are both written from it.

    by_hand: the provider's module holds the first tier's price as a constant,
    and only the manifest has the rest. A price that agrees is no news, and a
    route that comes back has no fresher one."""
    for row in rows:
        tiers = _published_tiers(row, by_hand=by_hand)
        price = result.prices.get(row.get("id")) if tiers else None
        if price is None or len(price.tiers) >= len(tiers):
            continue
        kept = published_price(row)
        assert kept is not None, "the spike gate read both prices of every tier"
        model_id = row["id"]
        result.prices[model_id] = kept
        if by_hand and price.tiers == [replace(kept.tiers[0], max_prompt_tokens=None)]:
            continue
        note = (
            f"kept tiered prices for {model_id}: the new data has {len(price.tiers)} instead of {len(kept.tiers)}; "
            "if that is right, remove price_tiers from the manifest by hand"
        )
        result.notes.append(note)
        result.price_holds[model_id] = note


def require_kept_tiers(before: list[Any], after: list[Any], *, by_hand: bool = False) -> None:
    """Refuse a manifest whose writer took the tiers from somewhere else than
    the result, and lost some."""
    published = {row["id"]: len(tiers) for row in before if (tiers := _published_tiers(row, by_hand=by_hand))}
    lost = sorted(row["id"] for row in after if isinstance(row, dict) and "input_token_price_per_m" in row
                  and len(row.get("price_tiers") or [row]) < published.get(row.get("id"), 0))
    if lost:
        raise ValueError("manifest writer dropped the long-prompt price of " + ", ".join(lost))


_PRICE_FIELDS = (
    "input_token_price_per_m", "output_token_price_per_m", "cached_input_token_price_per_m", "price_tiers",
)


def write_discovered_chat_manifest(
    result: ProviderPricingResult,
    *,
    manifest_path: Path,
    discovered_rows: dict[str, dict[str, Any]],
    source_url: str,
    pricing_source_url: str | None = None,
    operator_hold_reasons: dict[str, str] | None = None,
    confirmed_disabled_ids: Collection[str] = (),
    qualified_fixed_image_prices: dict[str, dict[str, int]] | None = None,
    prepare_rows: Callable[[list[Any]], None] | None = None,
    untested_ids: Collection[str] = (),
) -> list[str]:
    """Rebuild a chat-provider manifest from a fresh provider catalog.

    Discovery modules own model normalization. This shared writer owns the
    safety behavior: preserve annotations, never publish an unpriced route,
    tombstone only after repeated fresh misses, and block mass pruning.

    A discovered row with ``routable`` true passed its test, unless
    ``untested_ids`` names it: that lifts no hold for a failed test.
    """

    if manifest_path.exists():
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        raw = {"provider": result.slug, "models": []}
    rows = raw.get("models")
    if not isinstance(rows, list):
        raise RuntimeError(f"{result.slug} manifest has no models list")
    if not discovered_rows:
        guarded = guard_manifest_prune(rows, [], provider_slug=manifest_path.stem)
        if guarded is rows:
            return [f"{result.slug}: kept old manifest (mass-prune guard)"]
        raise RuntimeError(f"{result.slug} discovery returned no supported model rows")

    existing_by_id = {
        row["id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    present_rows: dict[str, dict[str, Any]] = {}
    request_priced_ids: set[str] = set()
    updated: list[str] = []
    appended: list[str] = []
    for model_id, discovered in sorted(discovered_rows.items()):
        existing = existing_by_id.get(model_id)
        if existing is None:
            row: dict[str, Any] = {
                "display_name": str(discovered.get("display_name") or model_id),
                "title": str(discovered.get("upstream_id") or model_id),
                "model_type": "chat",
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "endpoints": ["chat/completions"],
                "status": 1,
            }
            appended.append(model_id)
        else:
            row = dict(existing)
        row.update(discovered)
        # Modalities describe capabilities, not preference. Keep text first
        # and the remaining names alphabetical regardless of provider order.
        for field in ("input_modalities", "output_modalities"):
            if isinstance(row.get(field), list):
                row[field] = sorted(set(row[field]), key=lambda value: (value != "text", value))
        if discovered.get("routable") is True:
            # An explicit healthy signal from the provider adapter supersedes
            # machine-owned holds such as account-unfunded. Without removing
            # the stale reason, a funded account remains disabled forever even
            # after the adapter sets routable=true.
            row.pop("routable_reason", None)
            row.pop("unresolved_since", None)
            if model_id not in untested_ids:
                row.pop(CANARY_FAILURES_FIELD, None)
            elif existing is not None and existing.get("routable_reason") == CANARY_FAILED_REASON:
                row.update(routable=False, routable_reason=CANARY_FAILED_REASON)

        # A route that has retired keeps the last price it was sold at, whatever
        # is quoted since: a request authorized before the date can still settle.
        keeps_last_price = (
            existing is not None
            and existing.get("input_token_price_per_m") is not None
            and provider_model_retired(manifest_path.stem, model_id, str(row.get("upstream_id") or model_id))
        )
        if existing is not None and keeps_last_price:
            # Some adapters put a price in the discovered row itself.
            for field in _PRICE_FIELDS:
                row.pop(field, None)
                if field in existing:
                    row[field] = existing[field]
        price = result.prices.get(model_id)
        if price is not None:
            if row.get("routable_reason") == "price-unavailable":
                row.pop("routable", None)
                row.pop("routable_reason", None)
            if not keeps_last_price:
                tier = price.tiers[0]
                row["input_token_price_per_m"] = tier.prompt_micro_per_m
                row["output_token_price_per_m"] = tier.completion_micro_per_m
                if tier.prompt_cached_micro_per_m is None:
                    row.pop("cached_input_token_price_per_m", None)
                else:
                    row["cached_input_token_price_per_m"] = tier.prompt_cached_micro_per_m
                if len(price.tiers) == 1:
                    row.pop("price_tiers", None)
                else:
                    row["price_tiers"] = [
                        {
                            "max_prompt_tokens": price_tier.max_prompt_tokens,
                            "input_token_price_per_m": price_tier.prompt_micro_per_m,
                            "output_token_price_per_m": price_tier.completion_micro_per_m,
                            **(
                                {
                                    "cached_input_token_price_per_m": (
                                        price_tier.prompt_cached_micro_per_m
                                    )
                                }
                                if price_tier.prompt_cached_micro_per_m is not None
                                else {}
                            ),
                        }
                        for price_tier in price.tiers
                    ]
            updated.append(model_id)
        else:
            if not keeps_last_price:
                row.pop("input_token_price_per_m", None)
                row.pop("output_token_price_per_m", None)
                row.pop("cached_input_token_price_per_m", None)
                row.pop("price_tiers", None)
            fixed_image = (qualified_fixed_image_prices or {}).get(model_id)
            if (fixed_image and discovered.get("model_type") == "image" and discovered.get("endpoints") == ["images"]
                    and discovered.get("fixed_output_price_microdollars") == fixed_image
                    and all(type(v) is int and v > 0 for v in fixed_image.values())):
                request_priced_ids.add(model_id)
            elif request_billed_speech_price_is_valid(discovered) or request_billed_transcription_price_is_valid(discovered):
                request_priced_ids.add(model_id)
            elif (
                row.get("routable") is not False
                or row.get("routable_reason") == "price-unavailable"
            ):
                row["routable"] = False
                row["routable_reason"] = "price-unavailable"
        present_rows[model_id] = row

    rebuilt = reconcile_manifest_tombstones(
        rows,
        present_rows,
        priced_ids=set(result.prices) | request_priced_ids,
        source=result.source,
    )
    if prepare_rows is not None:
        prepare_rows(rebuilt)
    # Discovery and tombstone recovery never have authority to clear an
    # operator safety hold. Apply these at the final manifest boundary so a
    # delist/relist cycle cannot accidentally publish a held route.
    _apply_operator_holds(rebuilt, operator_hold_reasons)
    # The guard counts the routes that really leave sale. This writer states each
    # test's outcome; the refresh then keeps the routes with too few failures.
    leaving = [dict(row) if isinstance(row, dict) else row for row in rebuilt]
    proven = proven_canary_holds(rows, rebuilt, hold_now=result.broken_promises)
    keep_routes_until_repeated_failure(rows, leaving, hold_now=result.broken_promises)
    guarded = guard_manifest_prune(
        rows, leaving, provider_slug=manifest_path.stem, confirmed_disabled_ids={*confirmed_disabled_ids, *proven},
    )
    operator_hold_only = False
    operator_hold_changes = 0
    if guarded is rows:
        # A prune guard protects availability, but must never veto a deliberate
        # safety hold. Apply only the holds to the old manifest and discard all
        # other discovered changes from this refresh.
        rebuilt = [dict(row) if isinstance(row, dict) else row for row in rows]
        operator_hold_changes = _apply_operator_holds(rebuilt, operator_hold_reasons)
        if operator_hold_changes == 0:
            return [f"{result.slug}: kept old manifest (mass-prune guard)"]
        operator_hold_only = True

    rebuilt_by_id = {
        row["id"]: row
        for row in rebuilt
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    tombstoned = sorted(
        model_id
        for model_id, old_row in existing_by_id.items()
        if old_row.get("routable") is not False
        and rebuilt_by_id.get(model_id, {}).get("routable") is False
    )
    raw["models"] = rebuilt
    raw["provider"] = result.slug
    raw["source"] = source_url
    if pricing_source_url is not None:
        raw["pricing_source"] = pricing_source_url
    if not operator_hold_only:
        raw["generated_at"] = (
            datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
    raw["price_scale"] = "microdollars_per_million"
    raw["model_count"] = len(rebuilt)
    manifest_path.write_text(
        json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    if operator_hold_only:
        return [
            f"{result.slug}: applied {operator_hold_changes} operator hold(s); "
            "kept all other old rows (mass-prune guard)"
        ]

    changes: list[str] = []
    if appended:
        changes.append(f"appended {len(appended)}")
    if tombstoned:
        changes.append(f"tombstoned {len(tombstoned)} unavailable")
    suffix = f", {', '.join(changes)}" if changes else ""
    return [
        f"{result.slug}: refreshed provider_models/{manifest_path.name} "
        f"({len(updated)} priced rows{suffix})"
    ]


def _apply_operator_holds(
    rows: list[Any],
    operator_hold_reasons: dict[str, str] | None,
) -> int:
    changes = 0
    reasons = operator_hold_reasons or {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        reason = reasons.get(row.get("id"))
        if reason is None:
            continue
        if row.get("routable") is not False or row.get("routable_reason") != reason:
            changes += 1
        row["routable"] = False
        row["routable_reason"] = reason
    return changes


def _canary_failures(row: dict[str, Any]) -> int:
    count = row.get(CANARY_FAILURES_FIELD)
    return count if type(count) is int and count > 0 else 0


def refresh_refused(notes: Collection[str]) -> bool:
    """Whether write_discovered_chat_manifest kept the old rows. They then say
    nothing about this refresh's tests, so no test state belongs on them."""
    return any(note.endswith("(mass-prune guard)") for note in notes)


def _has_price(row: dict[str, Any]) -> bool:
    tiers = row.get("price_tiers") or [row]
    if isinstance(tiers, list) and all(isinstance(tier, dict) for tier in tiers):
        prices = [tier.get(field) for tier in tiers for field in ("input_token_price_per_m", "output_token_price_per_m")]
        if all(type(price) is int and price >= 0 for price in prices) and any(prices):
            return True
    fixed = row.get("fixed_output_price_microdollars")
    if isinstance(fixed, dict) and fixed and all(type(price) is int and price > 0 for price in fixed.values()):
        return True
    return request_billed_speech_price_is_valid(row) or request_billed_transcription_price_is_valid(row)


def _same_priced_offer(old: dict[str, Any], row: dict[str, Any]) -> bool:
    """Whether the tests of the committed row were of what the new row sells."""
    return _has_price(row) and all(old.get(field) == row.get(field) for field in ("upstream_id", "retirement_at"))


def _failed_live_routes(before: list[Any], after: list[Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """The committed and the new row of each route on sale whose test failed now."""
    live = {
        row["id"]: row for row in before
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row.get("routable") is not False
    }
    return [
        (live[row["id"]], row) for row in after
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] in live
        and row.get("routable") is False and row.get("routable_reason") == CANARY_FAILED_REASON
    ]


def proven_canary_holds(
    before: list[Any], after: list[Any], *, hold_now: Collection[str] = (),
) -> frozenset[str]:
    """The models whose own test requests are reason enough to end their sale,
    also for the mass-prune guard: CANARY_FAILURES_BEFORE_HOLD failures in a
    row, or a broken promise (``hold_now``). The guard is there for a page or a
    parser that breaks in one refresh. The refresh tests with the gateways' own
    keys, so requests that keep failing here fail for customers too."""
    return frozenset(
        row["id"] for old, row in _failed_live_routes(before, after)
        if row["id"] in hold_now
        or (_canary_failures(old) + 1 >= CANARY_FAILURES_BEFORE_HOLD and _same_priced_offer(old, row))
    )


def keep_routes_until_repeated_failure(
    before: list[Any], after: list[Any], *, hold_now: Collection[str] = (),
) -> dict[str, int]:
    """Undo in ``after`` each hold that rests on fewer than
    CANARY_FAILURES_BEFORE_HOLD failed tests in a row. Returns the models kept
    on sale this way, each with its failures so far.

    ``before`` is the committed manifest and ``after`` what this refresh wrote.
    Only a route that was live can be kept: a new, returning or held one still
    has to pass a test first. So does one whose upstream model or retirement
    changed, because the tests it passed were of another offer, and no route is
    on sale without a price. ``hold_now`` names the models whose test showed a
    broken promise, such as an answer from the wrong region: those are held at
    once.

    Only a passed test starts the count over (write_discovered_chat_manifest
    and the set_*_canary_state functions do that). A refresh that does not test
    a route leaves its count alone.
    """
    proven = proven_canary_holds(before, after, hold_now=hold_now)
    kept = {}
    for old, row in _failed_live_routes(before, after):
        if row["id"] in proven or not _same_priced_offer(old, row):
            continue
        for field in ("routable", "routable_reason"):
            row.pop(field, None)
            if field in old:
                row[field] = old[field]
        row[CANARY_FAILURES_FIELD] = kept[row["id"]] = _canary_failures(old) + 1
    for row in after:
        if not isinstance(row, dict):
            continue
        # Settlement prices are for calls still open when a route leaves sale.
        # Left on a live row, an old one makes the next hold look like a price
        # spike, which undoes the hold.
        row.pop(CANARY_FAILURES_FIELD if row.get("routable") is False else "settlement_prices", None)
    return kept


def models_requiring_canary(
    manifest_path: Path,
    discovered_model_ids: Collection[str],
    *,
    failure_reason: str = "provider-canary-failed",
    upstream_ids: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Recheck new, failed, returning delisted, and newly priced routes, and
    with ``upstream_ids`` those whose published upstream ID is another.

    A row listed while unpriced ("awaiting-price") has never passed a canary.
    When a price first appears it must pass one before it becomes routable:
    google/gemini-omni-1.1-flash went live on a parser price alone and failed
    every request, because the model is served only by the Interactions API
    (Sentry QUILL-ROUTER-GG).
    """

    if not manifest_path.exists():
        return frozenset(discovered_model_ids)
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return frozenset(discovered_model_ids)
    rows = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return frozenset(discovered_model_ids)
    existing = {
        row["id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    return frozenset(
        model_id
        for model_id in discovered_model_ids
        if model_id not in existing
        or existing[model_id].get("routable_reason")
        in {
            failure_reason, "delisted-upstream", "awaiting-price", "awaiting-canary",
            "awaiting-gateway-support", "partner-hosted",
        }
        or upstream_ids is not None
        and existing[model_id].get("upstream_id") != upstream_ids[model_id]
    )


def hourly_canary_window(
    model_ids: Collection[str], *, limit: int, now: datetime | None = None,
) -> tuple[str, ...]:
    """Bound paid probes and rotate the first probe too, in case of account throttling."""
    ordered = sorted(set(model_ids), key=lambda key: (hashlib.sha256(key.encode()).digest(), key))
    if not ordered or limit <= 0:
        return ()
    hour = int((now or datetime.now(UTC)).timestamp() // 3600)
    # Even a 429 on the first probe must not strand a fixed first model.
    size = min(limit, len(ordered))
    # Interleave blocks; each full sweep also rotates which model leads a block.
    blocks = (len(ordered) + size - 1) // size
    sweep, block = divmod(hour, blocks)
    start = (block * size + sweep) % len(ordered)
    return tuple((ordered + ordered)[start:start + size])


def routable_models_to_recheck(
    manifest_path: Path,
    candidate_model_ids: Collection[str],
    *,
    limit: int,
    now: datetime | None = None,
) -> frozenset[str]:
    """Pick up to ``limit`` currently routable rows to canary again this run.

    ``models_requiring_canary`` never rechecks a route that already passed,
    so a route that passes once stays routable until an operator acts. A
    provider whose live routes are flaky opts in by also canarying this set;
    CANARY_FAILURES_BEFORE_HOLD failures in a row then hold the route with the
    ordinary canary-failed reason and the next passing canary lifts it. When
    more routes are live than ``limit``, the window rotates each hour over a
    stable hash order, so every live route is rechecked within
    ``ceil(live / limit)`` hourly refreshes. A live route with a failure on
    record is checked in every refresh, whatever the window and the limit, so
    its failures are counted in a row.
    """

    if limit <= 0 or not manifest_path.exists():
        return frozenset()
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return frozenset()
    rows = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return frozenset()
    candidates = set(candidate_model_ids)
    live = sorted(
        {
            model_id
            for row in rows
            if isinstance(row, dict)
            and isinstance((model_id := row.get("id")), str)
            and model_id in candidates
            and row.get("routable", True) is not False
        },
        key=lambda model_id: (hashlib.sha256(model_id.encode("utf-8")).digest(), model_id),
    )
    if len(live) <= limit:
        return frozenset(live)
    failing = {row["id"] for row in rows if isinstance(row, dict) and row.get("id") in live and _canary_failures(row)}
    hour = int((now or datetime.now(UTC)).timestamp() // 3600)
    start = (hour * limit) % len(live)
    return frozenset((live + live)[start : start + limit]) | failing


def apply_canary_results(
    discovered_rows: dict[str, dict[str, Any]],
    *,
    checked_model_ids: Collection[str],
    healthy_model_ids: Collection[str],
    failure_reason: str = "provider-canary-failed",
) -> None:
    """Attach machine-owned route state before the shared manifest rebuild."""

    checked = set(checked_model_ids)
    healthy = set(healthy_model_ids)
    if not healthy <= checked:
        raise ValueError("healthy model ids must be a subset of checked model ids")
    for model_id in checked:
        row = discovered_rows.get(model_id)
        if row is None:
            continue
        row["routable"] = model_id in healthy
        if model_id in healthy:
            row.pop("routable_reason", None)
        else:
            row["routable_reason"] = failure_reason


def set_manifest_canary_state(
    manifest_path: Path,
    *,
    healthy: bool,
    failure_reason: str = "provider-canary-failed",
) -> None:
    """Fail routes closed while preserving unrelated operator holds."""

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    rows = raw.get("models")
    if not isinstance(rows, list):
        raise RuntimeError(f"{manifest_path.name} has no models list")
    for row in rows:
        if not isinstance(row, dict):
            continue
        if healthy:
            row.pop(CANARY_FAILURES_FIELD, None)
            if row.get("routable_reason") == failure_reason:
                row.pop("routable", None)
                row.pop("routable_reason", None)
        else:
            existing_reason = row.get("routable_reason")
            if row.get("routable") is False and existing_reason not in {
                None,
                failure_reason,
            }:
                continue
            row["routable"] = False
            row["routable_reason"] = failure_reason
    manifest_path.write_text(
        json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def set_manifest_model_canary_states(
    manifest_path: Path,
    *,
    checked_model_ids: Collection[str],
    healthy_model_ids: Collection[str],
    failure_reason: str = "provider-canary-failed",
) -> None:
    """Apply authenticated canary state per model without disturbing holds.

    The one hold a failed canary replaces is the unserved-route hold
    (``provider-route-unserved``). The refresh places that hold from
    configured-route probe evidence and lifts it on a timer, so if it stayed,
    the route would be published routable at expiry although the newest
    authenticated canary of that model failed. ``failure_reason`` is lifted
    only by a passing canary of the same model, so the replacement never makes
    a route more routable. A passing canary does not lift an unserved-route
    hold: that hold is the unserved step's to lift, as in the shared writer.
    """

    checked = set(checked_model_ids)
    healthy = set(healthy_model_ids)
    if not healthy <= checked:
        raise ValueError("healthy model ids must be a subset of checked model ids")
    superseded = {failure_reason, UNSERVED_ROUTE_HOLD_REASON}

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    rows = raw.get("models")
    if not isinstance(rows, list):
        raise RuntimeError(f"{manifest_path.name} has no models list")
    for row in rows:
        if not isinstance(row, dict) or row.get("id") not in checked:
            continue
        existing_reason = row.get("routable_reason")
        if row["id"] in healthy:
            row.pop(CANARY_FAILURES_FIELD, None)
            if existing_reason == failure_reason:
                row.pop("routable", None)
                row.pop("routable_reason", None)
            continue
        if row.get("routable") is False and existing_reason not in {None, *superseded}:
            continue
        row["routable"] = False
        row["routable_reason"] = failure_reason
        row.pop(UNSERVED_ROUTE_HELD_AT_FIELD, None)
    manifest_path.write_text(
        json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
