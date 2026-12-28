"""Evidence for the reviewed public model pages that have lost their live listing."""

import json
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import NotRequired, TypedDict

from trusted_router.catalog import META_MODEL_IDS, MODELS, is_publicly_listed
from trusted_router.model_changes import active_history, load_history
from trusted_router.provider_lifecycle import _utc_now, provider_retirements
from trusted_router.public_catalog_aliases import canonical_public_model_id


class ReviewedHistoryPage(TypedDict):
    compare: list[str]
    # Dated delisted-upstream observations from the named provider manifests.
    delisted: NotRequired[dict[str, str]]


# Exact former listings and comparison partners from the crawl report. A URL
# alone never qualifies a page: each archive also needs dated public evidence.
HISTORY_PAGES: dict[str, ReviewedHistoryPage] = json.loads(
    Path(__file__).with_name("data").joinpath("public_model_history_pages.json").read_text()
)


@dataclass(frozen=True)
class ModelHistory:
    removed: str
    providers: tuple[str, ...]
    replacements: tuple[str, ...]
    has_change_record: bool = False


@lru_cache(maxsize=1)
def _removed_routes() -> dict[str, tuple[str, tuple[str, ...]]]:
    latest: dict[str, tuple[str, str]] = {}
    providers: dict[str, set[str]] = {}
    for event in sorted(active_history(load_history()), key=lambda e: (e["effective_at"], e["recorded_at"], e["id"])):
        model_id = event["model"]
        if model_id not in HISTORY_PAGES:
            continue
        kind = event["type"]
        if kind in {"model_added", "model_removed"}:
            latest[model_id] = (kind, event["effective_at"])
        if kind == "model_removed":
            routes = (event["before"] or {}).get("endpoints", {}).values()
        elif kind == "endpoint_removed":
            routes = [event["before"] or {}]
        else:
            continue
        providers.setdefault(model_id, set()).update(r["provider"] for r in routes if r.get("provider"))
    return {
        model_id: (date, tuple(sorted(providers[model_id])))
        for model_id, (kind, date) in latest.items()
        if kind == "model_removed" and providers.get(model_id)
    }


def model_history(model_id: str) -> ModelHistory | None:
    # Live and operator-only catalog records both take precedence over archives.
    if model_id not in HISTORY_PAGES or model_id in MODELS:
        return None
    if canonical_public_model_id(model_id, MODELS) != model_id:
        return None
    # The catalog's own clock, so a model never leaves it before its archive opens.
    now = _utc_now()
    entry = _removed_routes().get(model_id)
    notices = [r for r in provider_retirements() if model_id in r.model_ids and r.effective_at <= now]
    replacements = tuple(sorted({
        candidate for notice in notices for candidate in notice.replacement_model_ids
        if (model := MODELS.get(candidate)) is not None and is_publicly_listed(model)
    }))
    if entry and datetime.fromisoformat(entry[0]) <= now:
        return ModelHistory(entry[0][:10], entry[1], replacements, has_change_record=True)
    if notices:
        latest = max(r.effective_at for r in notices)
        return ModelHistory(latest.date().isoformat(), tuple(sorted({r.provider for r in notices})), replacements)
    delisted = HISTORY_PAGES[model_id].get("delisted", {})
    if delisted:
        return ModelHistory(max(delisted.values()), tuple(sorted(delisted)), replacements)
    return None


# Restored pairs with Google Web impressions, 2026-09-07 through 2026-12-11.
SEARCH_VISIBLE_PAIRS: tuple[tuple[str, str], ...] = tuple(
    (left, right) for left, right in json.loads(
        Path(__file__).with_name("data").joinpath("search_visible_history_pairs.json").read_text()
    )
)


# Pages with Web impressions in Search Console, 2026-09-13 through 2026-12-12.
SEARCH_CONSOLE_ARCHIVE_PAGES: frozenset[tuple[str, ...]] = frozenset(
    tuple(sorted(model_ids, key=str.casefold)) for model_ids in json.loads(
        Path(__file__).with_name("data").joinpath("search_console_archive_pages.json").read_text(encoding="utf-8")
    )
)
SEARCH_CONSOLE_ARCHIVE_PAIRS: tuple[tuple[str, str], ...] = tuple(
    sorted((ids[0], ids[1]) for ids in SEARCH_CONSOLE_ARCHIVE_PAGES if len(ids) == 2)
)


def reviewed_history_pair(left: str, right: str) -> bool:
    return any(
        source in HISTORY_PAGES and peer in HISTORY_PAGES[source]["compare"]
        for source, peer in ((left, right), (right, left))
    )


def archive_indexable(model_ids: tuple[str, ...], histories: dict[str, ModelHistory | None]) -> bool:
    """Whether an archive page earns a place in search results and the sitemap.

    Preserve pages with recorded Search Console impressions, single-model
    archives with a listed successor, and featured archived comparisons.
    Other archive pages still render with noindex,follow.
    """
    if model_ids in SEARCH_CONSOLE_ARCHIVE_PAGES:
        return True
    if len(model_ids) == 2:
        return (model_ids[0], model_ids[1]) in SEARCH_VISIBLE_PAIRS
    history = histories.get(model_ids[0])
    return bool(history and history.replacements)


def visible_history_pairs(model_id: str | None = None) -> list[tuple[str, str]]:
    """Return indexable comparisons that still render as public archives."""
    pairs = []
    for left, right in dict.fromkeys((*SEARCH_VISIBLE_PAIRS, *SEARCH_CONSOLE_ARCHIVE_PAIRS)):
        if model_id is not None and model_id not in (left, right):
            continue
        if not reviewed_history_pair(left, right):
            continue
        archived = [mid for mid in (left, right) if model_history(mid)]
        if archived and all(
            mid in archived or (mid in MODELS and mid not in META_MODEL_IDS and is_publicly_listed(MODELS[mid]))
            for mid in (left, right)
        ):
            pairs.append((left, right))
    return pairs
