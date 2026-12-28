"""Application data for the approved landscape homepage.

The public catalog and /models view remain the source of prices and privacy.
The default selection shares /models' Featured list. The marketing fixture
contributes copy and privacy-tab ordering, never live values.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from trusted_router.brand_theme import brand_theme
from trusted_router.catalog import MODELS, PRIVACY_TIER_LABELS
from trusted_router.catalog_aliases import model_display_name
from trusted_router.catalog_data import PRIVACY_TIER_CONFIDENTIAL
from trusted_router.homepage_skyline import skyline_models
from trusted_router.provider_branding import provider_logo_url

if TYPE_CHECKING:
    from trusted_router.routes.catalog import _PublicCatalogPayload

logger = logging.getLogger(__name__)
_model_count_failure_logged = False


_ROOT = Path(__file__).parent
_PUBLISHERS = {
    "anthropic": "anthropic",
    "openai": "openai",
    "google": "google-ai-studio",
    "x-ai": "grok",
    "deepseek": "deepseek",
    "z-ai": "zai",
    "moonshotai": "kimi",
    "minimax": "minimax",
    "qwen": "qwen",
}

# The model strip under the hero: each lab's current flagship, then two low-cost
# models. The catalog has no release dates or flagship flag, so a person picks
# the IDs; names come from the live catalog and unlisted models drop out.
HERO_MODELS: tuple[str, ...] = (
    "anthropic/claude-fable-5.2",
    "openai/gpt-6.3-astra",
    "google/gemini-4-argon",
    "x-ai/grok-4.7",
    "deepseek/deepseek-v4-pro-0813",
    "z-ai/glm-5.4",
    "moonshotai/kimi-k3.1-pro",
    "minimax/minimax-m4",
    "z-ai/glm-5.3-flash",
    "deepseek/deepseek-v4.1-flash-1214",
)


@dataclass(frozen=True)
class NewModelCard:
    """One card in "Newest models". Name, price and privacy come from the live catalog."""

    added: date  # when TrustedRouter first listed it, from data/model_changes.jsonl
    blurb: str
    model_id: str
    logo: str = ""  # provider-logos slug, for makers without a homepage icon
    sibling: tuple[str, str] | None = None  # (model ID, short name) sharing the card


# People choose these models, their order and the one-line copy: the catalog has no
# release dates, and most additions are variants or old models on a new provider.
NEWEST_MODELS: tuple[NewModelCard, ...] = (
    NewModelCard(
        date(2026, 12, 25), "Moonshot AI's first Flash model, built for speed and low cost.",
        "moonshotai/kimi-k3-2-flash",
    ),
    NewModelCard(
        date(2026, 12, 14), "A popular open-weight model, now with computer use and parallel tool calls.",
        "deepseek/deepseek-v4.1-flash-1214",
    ),
    NewModelCard(
        date(2026, 12, 20), "A free, text-only preview from a stealth lab.", "stealth/eliza-quark", "stealth",
    ),
    NewModelCard(
        date(2026, 12, 17), "Open-weight models for coding and agents, in preview. From France.",
        "mistralai/mistral-5-flash", "mistral", ("mistralai/mistral-5-nano", "Nano"),
    ),
    NewModelCard(
        date(2026, 12, 16), "An open model that helps agents make quick calls, like which tool to use.",
        "nvidia/nemotron-3.5-decision-8b", "nvidia-nim",
    ),
    NewModelCard(
        date(2026, 12, 21), "From Anthropic.", "anthropic/claude-opus-5.6",
        sibling=("anthropic/claude-sonnet-5.6", "Sonnet 5.6"),
    ),
    NewModelCard(date(2026, 12, 23), "A tiny, nearly free model.", "hixtube/peanut", "hixtube"),
)
# An unattended list must not keep calling old models new: cards leave after this
# long, and the section goes once too few are left to fill a row.
NEWEST_MODEL_DAYS = 60
NEWEST_MODELS_MIN_CARDS = 3


def newest_models_shown(visitor_fingerprint: str | None) -> bool:
    """Show the section to half of homepage visitors, so its effect can be measured.

    The fingerprint is the anonymous one already logged with every acquisition event,
    so analysis can tell the two halves apart with no new tracking: a first hex digit
    of 0-7 sees the section. Visitors we do not measure always see it.
    """
    return visitor_fingerprint is None or visitor_fingerprint[0] in "01234567"


@lru_cache(maxsize=1)
def _content() -> dict[str, Any]:
    return json.loads((_ROOT / "templates/homepage/content.json").read_text())


def publisher_icons() -> dict[str, str]:
    """Lab icon per model publisher, shared by the homepage and the site header search."""
    return {
        publisher: f"/static/homepage/provider-{asset}.png"
        for publisher, asset in _PUBLISHERS.items()
    }


def _catalog_for_copy() -> _PublicCatalogPayload | None:
    global _model_count_failure_logged
    from trusted_router.routes.catalog import _current_catalog_payload

    try:
        catalog = _current_catalog_payload()
    except Exception:  # noqa: BLE001 - the header label is not worth a 500 on /status
        # Every public page calls this, so log the traceback once per outage, not per request.
        if not _model_count_failure_logged:
            logger.exception("header model count unavailable")
            _model_count_failure_logged = True
        return None
    _model_count_failure_logged = False
    return catalog


def live_model_count() -> int:
    catalog = _catalog_for_copy()
    return len(catalog.shapes) if catalog is not None else 0


def callable_catalog_counts() -> tuple[int, int]:
    """Return direct and total callable model IDs from the same API snapshot."""
    payload = _catalog_for_copy()
    return payload.callable_counts if payload is not None else (0, 0)


def callable_catalog_flags() -> dict[str, tuple[bool, bool]]:
    """Model ID to (usable with credits, usable with the customer's own key).

    Empty when the catalog cannot be read; /models then lists every model rather than failing.
    """
    payload = _catalog_for_copy()
    return payload.callable_flags if payload is not None else {}


def public_catalog_claim() -> str:
    """Count callable IDs accepted in the API's model field, rounded down."""
    _, listed = callable_catalog_counts()
    milestone = listed // 100 * 100
    return f"{milestone:,}+ models" if milestone else "the model catalog"


# Copy held in module data (page titles, FAQ answers, comparison rows) is
# written before the catalog is readable, so it carries this placeholder and
# the renderer swaps in the current claim. Templates call the function instead.
CATALOG_CLAIM_PLACEHOLDER = "[[catalog-models]]"


_T = TypeVar("_T")


def fill_catalog_claim(text: _T) -> _T:
    """Swap the placeholder for the current claim; non-text passes through."""
    if isinstance(text, str) and CATALOG_CLAIM_PLACEHOLDER in text:
        return text.replace(CATALOG_CLAIM_PLACEHOLDER, public_catalog_claim())  # type: ignore[return-value]
    return text


@lru_cache(maxsize=1)
def homepage_assets_version() -> str:
    """Fingerprint of static/homepage/*.css|js, the homepage's ?v= token."""
    digest = hashlib.sha256()
    for asset in sorted((_ROOT / "static/homepage").glob("*")):
        if asset.suffix in {".css", ".js"}:
            digest.update(asset.read_bytes())
    return digest.hexdigest()[:12]


def _newest_models(public_ids: set[str], today: date) -> list[dict[str, Any]]:
    from trusted_router.dashboard import _catalog_row_facts, _model_view, _short_dollars

    icons = publisher_icons()
    cards = []
    for card in NEWEST_MODELS:
        if today - card.added > timedelta(days=NEWEST_MODEL_DAYS):
            continue
        links: list[dict[str, Any]] = []
        views: list[dict[str, Any]] = []
        for model_id, short_name in ((card.model_id, ""), card.sibling or ("", "")):
            if model_id not in public_ids or model_id not in MODELS:
                continue
            view = _model_view(MODELS[model_id], test_mode=True)
            # Image models and routing aliases have no per-token price to show.
            if not view["prepaid"] or view["prompt_price_sort"] is None:
                continue
            # Catalog names read "Lab: Model". The short name only works after the first model's.
            name = str(view["name"]).split(": ", 1)[-1]
            links.append({"name": short_name if short_name and links else name, "href": view["detail_href"]})
            views.append(view)
        if not links:
            continue
        inputs = {view["prompt_price_sort"] for view in views}
        facts = [_catalog_row_facts(view) for view in views]
        cards.append({
            "links": links,
            "blurb": card.blurb,
            "icon": icons.get(card.model_id.split("/")[0]) or provider_logo_url(card.logo),
            "price": _short_dollars(min(inputs), digits=2),  # as the homepage table below
            "price_from": len(inputs) > 1 or any(" to " in str(view["prompt_price"]) for view in views),
            # An unknown output price is None, which is not free.
            "free": all(view["prompt_price_sort"] == 0 == view["completion_price_sort"] for view in views),
            # Trusted routes meet the Verified level too, so both show the one badge.
            "verified": all(fact["privacy_level"] in {"confidential", "trusted"} for fact in facts),
        })
    return cards if len(cards) >= NEWEST_MODELS_MIN_CARDS else []


def _hero_model_name(name: str) -> str:
    """Drop a leading "Lab: " and a trailing MMDD build date, which the strip has no room to explain."""
    return re.sub(r" \d{4}$", "", name.split(": ", 1)[-1])


def _hero_models(public_ids: set[str]) -> list[dict[str, str]]:
    from trusted_router.dashboard import _BRAND_DISPLAY_NAMES

    icons = publisher_icons()
    models = []
    for model_id in HERO_MODELS:
        if model_id not in public_ids or model_id not in MODELS:
            continue
        publisher = model_id.split("/")[0]
        models.append({
            "id": model_id,
            "lab": _BRAND_DISPLAY_NAMES.get(publisher, publisher),
            "name": _hero_model_name(model_display_name(MODELS[model_id])),
            "icon": icons.get(publisher, "/static/homepage/mark.svg"),
        })
    return models


def homepage_context(
    api_base_url: str, *, show_newest_models: bool = True, show_skyline: bool = False,
) -> dict[str, Any]:
    # Lazy imports avoid the dashboard renderer's import cycle. Reuse its exact
    # Credits-only pricing/provider aggregation instead of duplicating it here.
    from trusted_router.dashboard import (
        MODEL_DISCOVERY_PRIORITY,
        _catalog_row_facts,
        _model_view,
        _price,
        _short_dollars,
    )
    from trusted_router.routes.catalog import _current_catalog_payload

    content = _content()
    catalog = _current_catalog_payload()
    public_ids = {shape["id"] for shape in catalog.shapes}
    icons = publisher_icons()
    views: dict[str, dict[str, Any]] = {}
    lists: dict[str, list[dict[str, Any]]] = {}
    for key in ("all", "z", "c"):
        # The default view shares /models' hand-selected Featured list.
        selected = MODEL_DISCOVERY_PRIORITY if key == "all" else tuple(
            content["catalog"]["models"][fixture_id]["id"]
            for fixture_id in content["catalog"]["lists"][key]
        )
        rows = []
        for model_id in selected:
            if model_id not in public_ids or model_id not in MODELS:
                continue
            if model_id not in views:
                # The homepage needs no request analytics.
                views[model_id] = _model_view(MODELS[model_id], test_mode=True)
            view = views[model_id]
            if not view["prepaid"]:
                continue
            if key == "z" and not view["zdr_available"]:
                continue
            if key == "c" and not (view["e2e_available"] and view["zdr_available"]):
                continue
            labels = []
            if view["zdr_available"]:
                labels.append("ZDR")
            if view["e2e_available"]:
                labels.append("E2EE")
            # One chip per row: the strongest level the model reaches, decided
            # by the same rule as the /models list (Confidential requires ZDR).
            privacy = str(_catalog_row_facts(view)["privacy_level"])
            rows.append({
                "id": model_id,
                "name": view["name"],
                # Catalog names read "Lab: Model"; the lab names the icon.
                "lab": view["name"].split(":", 1)[0],
                "detail_href": view["detail_href"],
                "icon": icons.get(model_id.split("/")[0], "/static/homepage/mark.svg"),
                "provider_count": view["provider_count"],
                "route_labels": labels,
                "privacy": privacy,
                # Rounded for the row; the exact figures stay in the opened row.
                "input_short": _short_dollars(int(view["prompt_price_sort"]), digits=2),
                "output_short": _short_dollars(int(view["completion_price_sort"]), digits=2),
                "input_price": _price(int(view["prompt_price_sort"]), include_zero=True).replace("/1M", ""),
                "input_from": " to " in str(view["prompt_price"]),
                "output_price": _price(int(view["completion_price_sort"]), include_zero=True).replace("/1M", ""),
                "output_from": " to " in str(view["completion_price"]),
                "context": view["context_length_compact"],
            })
        lists[key] = rows
    migration = dict(content["migration"], base_url=api_base_url)
    migration["agent_prompt"] = migration["agent_prompt"].replace(
        content["migration"]["base_url"], api_base_url,
    )
    breadth = public_catalog_claim()
    sentence_breadth = breadth[0].upper() + breadth[1:]
    return {
        "homepage_version": homepage_assets_version(),
        # Also the page's meta description, so it stays the same in both halves of the skyline test.
        "homepage_description": content["hero"]["subtitle"].format(breadth=breadth),
        # The skyline is drawn in the NYTE theme's colours.
        "skyline_models": skyline_models() if show_skyline and brand_theme() == "nyte" else (),
        "skyline_description": content["hero"]["skyline_subtitle"].format(breadth=sentence_breadth),
        "skyline_description_phone": content["hero"]["skyline_subtitle_phone"].format(breadth=sentence_breadth),
        "newest_models": _newest_models(public_ids, datetime.now(UTC).date()) if show_newest_models else [],
        # The product's own name for this level, so a rename in the catalog reaches the badge.
        "verified_label": PRIVACY_TIER_LABELS[PRIVACY_TIER_CONFIDENTIAL],
        "hero_models": _hero_models(public_ids),
        "homepage_pricing": _pricing_comparison(public_ids),
        "homepage_catalog": {
            "total": len(public_ids),
            "lists": lists,
            "checked_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        },
        "homepage_data": {
            "migration": migration,
            "tooltips": content["tooltips"],
            "catalog_total": len(public_ids),
        },
    }


def _pricing_comparison(public_ids: set[str]) -> dict[str, Any] | None:
    """Compare the approved example's current Credits routes, as /models does."""
    from trusted_router.dashboard import _credits_endpoints, _price, endpoints_for_model

    model_id = "z-ai/glm-5.3-flash"
    if model_id not in public_ids or model_id not in MODELS:
        return None
    endpoints = _credits_endpoints(endpoints_for_model(model_id))
    prices = [endpoint.prompt_price_microdollars_per_million_tokens for endpoint in endpoints]
    if not prices or any(price < 0 for price in prices):
        return None
    low, high = min(prices), max(prices)
    ratio = Decimal(high) / Decimal(low) if low > 0 and high > low else None
    return {
        "name": model_display_name(MODELS[model_id]),
        "href": f"/models/{model_id}",
        "low": _price(low, include_zero=True).replace("/1M", ""),
        "high": _price(high, include_zero=True).replace("/1M", ""),
        "has_range": high > low,
        "ratio": f"{ratio:.1f}" if ratio is not None and ratio >= Decimal("1.05") else None,
    }
