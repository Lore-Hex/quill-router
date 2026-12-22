"""App and model rankings for Confidential traffic and for all privacy levels.

Mechanic (OpenRouter's /rankings, kept): an app names itself with headers
on its own requests -- HTTP-Referer is its unique id, X-NYTE-Title (or
X-OpenRouter-Title / X-Title) its display name. No application, no review.
/encrypted-ai counts only tokens served on Confidential or Trusted routes.
/app-rankings counts tokens across all privacy levels.

Three kinds of listing:
- verified: observed on the exchange with encrypted tokens in the window.
  Its name and referer domain are self-reported headers, so observed traffic
  is never matched to a curated company: traffic that names one (by title or
  domain) is held out of the ranking unless an operator confirmed that
  company's claim (``confirmed`` in the listing data).
- self_attested / on_device: curated, the vendor's own claim, linked to the
  page where it can be checked.
- watchlist: curated, "Not verified" -- a statement about our evidence, never
  "not encrypted", which would be a claim about their stack.

Privacy: public catalog IDs rank separately, never paired with an app.
No workspace, key or prompt enters either ranking. ``hidden`` in the listing data drops
an app from the verified ranking (OpenRouter's opt-out); exchange-wide
totals still count its tokens.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from trusted_router.catalog import MODELS, endpoints_for_model
from trusted_router.catalog_data import PRIVACY_TIER_CONFIDENTIAL
from trusted_router.catalog_privacy import endpoint_privacy_tier

LISTINGS_PATH = Path(__file__).parent / "data" / "encrypted_ai_directory.json"

# (window name, label, snapshot field suffix). The builder sums each window.
WINDOWS: tuple[tuple[str, str, str], ...] = (
    ("day", "Last 24 hours", "1"),
    ("week", "Last 7 days", "7"),
    ("month", "Last 30 days", "30"),
)
DEFAULT_WINDOW = "month"
MODEL_LIMIT = 50

_CATEGORY_ALIASES = {
    "code": "coding", "code-gen": "coding", "programming": "coding",
    "coding-agent": "coding", "ide": "coding", "cli-agent": "coding",
    "chatbot": "chat", "chat-ui": "chat", "chat-client": "chat",
    "role-play": "roleplay", "character": "roleplay", "rp": "roleplay",
    "video": "media", "image": "media", "image-gen": "media", "video-gen": "media",
    "creative-writing": "writing", "translation": "writing",
    "search": "research", "rag": "research", "data-analysis": "research",
    "workflow": "automation", "workflows": "automation",
    "cli": "developer-tools", "sdk": "developer-tools", "api": "developer-tools",
    "benchmark": "evaluation", "evals": "evaluation", "social-media": "social",
    "personal-assistant": "assistant",
}

# Gateway and first-party labels, not apps: the attested gateway stamps
# "attested-gateway" on every request that names no app.
_NOT_APPS = frozenset({
    "",
    "attested-gateway",
    "trustedrouter",
    "trustedrouter gateway",
    "trustedrouter synthetic",
    "trustedrouter batch",
    "trustedrouter mcp",
})

TIERS: tuple[tuple[str, str], ...] = (
    ("verified", "Verified encrypted"),
    ("self_attested", "Encrypted, self-attested"),
    ("on_device", "On-device or local-first"),
    ("watchlist", "Watchlist"),
)


def _domain(value: str) -> str:
    """Casefolded, without "www.": how titles, domains and the listing data
    are compared."""
    # A fully qualified "muse.ai." is the same host as "muse.ai".
    return value.strip().casefold().rstrip(".").removeprefix("www.")


@dataclass(frozen=True)
class Listing:
    slug: str
    name: str
    url: str
    tier: str
    category: str
    description: str
    verify_url: str | None = None
    yc_batch: str | None = None
    # Titles and referer domains naming this company. Observed traffic that
    # carries one is held out of the ranking unless ``confirmed``.
    matches: tuple[str, ...] = ()
    # An operator confirmed the company owns its listed domains; only then
    # may traffic from those domains rank, under its listing.
    confirmed: bool = False


@dataclass(frozen=True)
class Directory:
    categories: tuple[tuple[str, str], ...]
    consumer_categories: frozenset[str]
    listings: tuple[Listing, ...]
    hidden: frozenset[str]
    reviewed_categories: Mapping[str, str] = field(default_factory=dict)
    profiles: Mapping[str, Listing] = field(default_factory=dict)
    by_header: Mapping[str, Listing] = field(default_factory=dict)


@cache
def directory() -> Directory:
    raw = json.loads(LISTINGS_PATH.read_text(encoding="utf-8"))
    tiers = {slug for slug, _label in TIERS}
    categories = tuple((str(c["slug"]), str(c["label"])) for c in raw["categories"])
    known = {slug for slug, _label in categories}
    hints: dict[str, str] = {}
    for category, names in raw.get("reviewed_categories", {}).items():
        if category not in known:
            raise ValueError(f"unknown app category: {category}")
        for name in names:
            key = _domain(name)
            if key in hints:
                raise ValueError(f"duplicate app category assignment: {key}")
            hints[key] = category
    listings = []
    for item in raw["listings"]:
        listing = Listing(
            slug=str(item["slug"]),
            name=str(item["name"]),
            url=str(item["url"]),
            tier=str(item["tier"]),
            category=str(item["category"]),
            description=str(item["description"]),
            verify_url=item.get("verify_url"),
            yc_batch=item.get("yc_batch"),
            # The company's own name and URL domain always count.
            matches=tuple(dict.fromkeys(_domain(str(m)) for m in (
                item["name"], urlparse(str(item["url"])).hostname or "", *item.get("matches", ()),
            ) if str(m).strip())),
            confirmed=bool(item.get("confirmed", False)),
        )
        if listing.tier not in tiers - {"verified"} or listing.category not in known:
            raise ValueError(f"encrypted AI listing {listing.slug}: bad tier or category")
        listings.append(listing)
    # Only editorial entries get public URLs. Never derive a slug, outbound
    # link or search metadata from an untrusted request header.
    profiles = {item.slug: item for item in listings}
    by_header: dict[str, Listing] = {}
    for item in raw["reviewed_apps"]:
        profile = Listing(
            slug=item["slug"], name=item["name"], category=item["category"],
            url=item["url"], description=item["description"], tier="observed",
        )
        if profile.category not in known or profile.slug in profiles:
            raise ValueError(f"bad app profile: {profile.slug}")
        profiles[profile.slug] = profile
        for value in [profile.name, *item["domains"], *item.get("titles", ())]:
            key = _domain(value)
            if key in hints or key in by_header:
                raise ValueError(f"duplicate app category assignment: {key}")
            by_header[key] = profile
    for slug, profile in profiles.items():
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) or not profile.url.startswith("https://"):
            raise ValueError(f"invalid app profile URL: {slug}")
    return Directory(
        categories=categories,
        consumer_categories=frozenset(str(c) for c in raw["consumer_categories"]),
        listings=tuple(listings),
        hidden=frozenset(_domain(str(h)) for h in raw.get("hidden", ())),
        reviewed_categories=hints,
        profiles=profiles,
        by_header=by_header,
    )


@cache
def _confidential_providers() -> frozenset[str]:
    """Providers whose every catalog endpoint is Confidential or better.

    Used only for a model id the catalog no longer lists: a retired model on
    such a provider was still served on attested hardware.
    """
    tiers: dict[str, list[int]] = defaultdict(list)
    for model_id in MODELS:
        for endpoint in endpoints_for_model(model_id):
            tiers[endpoint.provider].append(endpoint_privacy_tier(endpoint))
    return frozenset(
        provider for provider, values in tiers.items()
        if values and min(values) >= PRIVACY_TIER_CONFIDENTIAL
    )


def is_confidential_route(provider: str, model: str) -> bool:
    if model in MODELS:
        return any(
            endpoint.provider == provider
            and endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_CONFIDENTIAL
            for endpoint in endpoints_for_model(model)
        )
    return provider in _confidential_providers()


def _domain_matches(domain: str, match: str) -> bool:
    """A referer domain belongs to a listed domain, or to a subdomain of it."""
    return "." in match and (domain == match or domain.endswith("." + match))


def _placement(directory_: Directory, title: str, domain: str) -> tuple[bool, Listing | None]:
    """Whether observed traffic may rank, and the listing it ranks under.

    Names and domains are self-reported, so traffic that names a curated
    company -- its domain (or a subdomain), its name or a listed spelling --
    is held out. The one exception is a confirmed company's own domain: that
    traffic ranks under its listing, and a title alone never attaches it.
    """
    title_key = _domain(title)
    by_domain = next(
        (listing for listing in directory_.listings
         if domain and any(_domain_matches(domain, match) for match in listing.matches)),
        None,
    )
    by_title = next(
        (listing for listing in directory_.listings
         if title_key and (title_key in listing.matches
                           or any(_domain_matches(title_key, match) for match in listing.matches))),
        None,
    )
    if by_domain is not None:
        if by_domain.confirmed and by_title in (None, by_domain):
            return True, by_domain
        return False, None
    return by_title is None, None


def _app_category(data: Directory, app: Mapping[str, Any], labels: Mapping[str, str]) -> str:
    # Editorial labels describe a product, not proof that the caller owns it.
    # Use exact matches, never a substring match or a guess based on usage.
    for key in (app["domain"], _domain(app["name"])):
        if key in data.by_header:
            return data.by_header[key].category
        if key in data.reviewed_categories:
            return data.reviewed_categories[key]
    for tag in app.get("categories") or ():
        category = _CATEGORY_ALIASES.get(tag, tag)
        if category != "other" and category in labels:
            return category
    return "local-client" if app["domain"].endswith(".local") else "other"


def _profile_for_app(data: Directory, name: str, domain: str) -> Listing | None:
    # A title cannot override a different domain or nominate a new website.
    by_name = data.by_header.get(_domain(name))
    if not domain:
        return by_name
    by_domain = data.by_header.get(domain)
    return by_domain if by_name is None or by_name == by_domain else None


def _public_app(title: str, domain: str, hidden: frozenset[str]) -> bool:
    # Never turn local addresses or personal email headers into public listings.
    if domain and (
        not re.fullmatch(r"(?:[a-z0-9-]{1,63}\.)+[a-z]{2,63}", domain)
        or domain.endswith((".localhost", ".internal", ".lan", ".home", ".localdomain"))
    ):
        return False
    title_key = _domain(title)
    if domain.endswith(".local") and (title_key == domain or title_key in _NOT_APPS):
        return False
    if title_key.endswith((".local", ".lan", ".localhost", ".internal", ".home")):
        return False
    if re.search(r"\S+@\S+\.\S+", title) or "://" in title or re.fullmatch(r"[\d.]+", title):
        return False
    return not any(
        title_key == entry or _domain_matches(title_key, entry) or _domain_matches(domain, entry)
        for entry in hidden
    )


def aggregate_encrypted_ai(rows: Iterable[Mapping[str, Any]], *, generated_at: str) -> dict[str, Any]:
    """Rank apps by encrypted tokens per window from builder rows.

    A row is one (app, referer domain, provider, model) with tokens and
    requests summed per window: ``t1/r1``, ``t7/r7``, ``t30/r30``. An app's
    identity is its referer domain when it sends one (OpenRouter's rule),
    else its title; its display name is its most-used title.
    """
    hidden = directory().hidden
    per_app: dict[str, dict[str, Any]] = {}
    exchange = {name: {"tokens": 0, "requests": 0} for name, _label, _suffix in WINDOWS}
    # Reuse the same bounded organic scan. Only publish the order of catalog
    # models, never the per-app/model combination or the underlying volumes.
    volumes: dict[str, dict[str, dict[str, int]]] = {
        name: {"models": defaultdict(int), "all_models": defaultdict(int)}
        for name, _label, _suffix in WINDOWS
    }
    for row in rows:
        title = str(row.get("app") or "").strip()
        domain = _domain(str(row.get("ref") or ""))
        model = str(row.get("model") or "")
        confidential = is_confidential_route(str(row.get("provider") or ""), model)
        for name, _label, suffix in WINDOWS:
            tokens = int(row.get(f"t{suffix}") or 0)
            if tokens > 0 and model in MODELS:
                volumes[name]["all_models"][model] += tokens
                if confidential:
                    volumes[name]["models"][model] += tokens
            if confidential:
                exchange[name]["tokens"] += tokens
                exchange[name]["requests"] += int(row.get(f"r{suffix}") or 0)
        if title.casefold() in _NOT_APPS and not domain:
            continue
        if not _public_app(title, domain, hidden):
            continue
        key = domain or title.casefold()
        app = per_app.setdefault(key, {
            "titles": defaultdict(int), "domain": domain, "categories": set(),
            **{f"{kind}{suffix}": 0 for _n, _l, suffix in WINDOWS for kind in ("enc_t", "enc_r", "all_t")},
        })
        if title and title.casefold() not in _NOT_APPS:
            app["titles"][title] += int(row.get("r30") or 0)
        app["categories"].update(str(c) for c in row.get("categories") or ())
        for _name, _label, suffix in WINDOWS:
            tokens = int(row.get(f"t{suffix}") or 0)
            app[f"all_t{suffix}"] += tokens
            if confidential:
                app[f"enc_t{suffix}"] += tokens
                app[f"enc_r{suffix}"] += int(row.get(f"r{suffix}") or 0)

    windows: dict[str, Any] = {}
    for name, label, suffix in WINDOWS:
        ranked: list[dict[str, Any]] = []
        for key, app in per_app.items():
            encrypted = app[f"enc_t{suffix}"]
            total = app[f"all_t{suffix}"]
            if total <= 0:
                continue
            titles = app["titles"]
            display = max(titles, key=lambda t: (titles[t], t)) if titles else app["domain"] or key
            ranked.append({
                "key": key,
                "name": display,
                "domain": app["domain"],
                "categories": sorted(app["categories"]),
                "encrypted_tokens": encrypted,
                "encrypted_requests": app[f"enc_r{suffix}"],
                "encrypted_share": encrypted / total,
                "total_tokens": total,
            })
        ranked.sort(key=lambda a: (-a["total_tokens"], a["name"].casefold(), a["key"]))
        for entry in ranked:
            del entry["total_tokens"]
        encrypted_apps = sorted(
            (a for a in ranked if a["encrypted_tokens"] > 0),
            key=lambda a: (-a["encrypted_tokens"], a["name"].casefold(), a["key"]),
        )
        windows[name] = {
            "label": label,
            "apps": encrypted_apps,
            "all_apps": [
                {k: a[k] for k in ("name", "domain", "categories", "encrypted_share")}
                for a in ranked
            ],
            **{
                kind: sorted(counts, key=lambda mid: (-counts[mid], mid))[:MODEL_LIMIT]
                for kind, counts in volumes[name].items()
            },
            "exchange_encrypted_tokens": exchange[name]["tokens"],
            "exchange_encrypted_requests": exchange[name]["requests"],
        }
    return {"generated_at": generated_at, "windows": windows}


def directory_view(
    snapshot: Mapping[str, Any] | None, *, all_privacy: bool = False, models_only: bool = False,
    window_name: str | None = None, category_filter: str | None = None,
) -> dict[str, Any]:
    """Everything the page renders: the observed ranking per window, the
    curated tiers, and the headline counts.

    Observed traffic that names a curated company ranks only from that
    company's own domain and only once an operator confirmed its claim (see
    _placement); otherwise anyone could put a named company in the Verified
    table with two headers. A confirmed company leaves its curated tier.
    """
    directory_ = directory()
    labels = dict(directory_.categories)
    app_field = "all_apps" if all_privacy else "apps"
    model_field = "all_models" if all_privacy else "models"
    # Older workers publish only the encrypted table during a rolling release.
    published = (snapshot or {}).get("windows") or {}
    required = model_field if models_only else app_field
    available = all(required in published.get(n, {}) for n, _, _ in WINDOWS)
    windows: list[dict[str, Any]] = []
    for name, label, _suffix in WINDOWS:
        window = published[name] if available else {}
        apps: list[dict[str, Any]] = []
        for app in (() if models_only else window.get(app_field) or []):
            if not _public_app(app["name"], app["domain"], directory_.hidden):
                continue
            ranks, listing = _placement(directory_, str(app.get("name") or ""), str(app.get("domain") or ""))
            if not ranks:
                continue
            profile = listing or _profile_for_app(directory_, app["name"], app["domain"])
            category = profile.category if profile else _app_category(directory_, app, labels)
            domain = app["domain"] if not app["domain"].endswith(".local") else ""
            apps.append({
                "name": app["name"],
                "domain": domain,
                "encrypted_share": app["encrypted_share"],
                "rank": len(apps) + 1,
                "listing": listing,
                "profile": profile,
                "category": category,
                "url": f"https://{domain}" if domain else None,
                "consumer": category in directory_.consumer_categories,
            })
        windows.append({
            "name": name,
            "label": label,
            "apps": apps,
            "models": [MODELS[mid] for mid in window.get(model_field, ()) if mid in MODELS],
            "consumer_count": sum(1 for a in apps if a["consumer"]),
            "exchange_encrypted_tokens": int(window.get("exchange_encrypted_tokens") or 0),
        })
    # A confirmed company is verified: its curated card would say otherwise.
    curated = {
        tier: [listing for listing in directory_.listings if listing.tier == tier and not listing.confirmed]
        for tier, _label in TIERS if tier != "verified"
    }
    selected = window_name if window_name in {n for n, _, _ in WINDOWS} else DEFAULT_WINDOW
    selected_window = next(w for w in windows if w["name"] == selected)
    active_category = category_filter if not models_only and category_filter in labels else ""
    if active_category:
        selected_window = {
            **selected_window,
            "apps": [a for a in selected_window["apps"] if a["category"] == active_category],
        }
        curated = {
            tier: [item for item in items if item.category == active_category]
            for tier, items in curated.items()
        }
    return {
        "available": available,
        "all_privacy": all_privacy,
        "base_path": "/app-rankings" if all_privacy else "/encrypted-ai",
        "models_only": models_only,
        "selected": selected_window,
        "category_filter": active_category,
        "generated_at": (snapshot or {}).get("generated_at"),
        "windows": windows,
        "default_window": DEFAULT_WINDOW,
        "tiers": dict(TIERS),
        "curated": curated,
        "categories": [
            (slug, label) for slug, label in directory_.categories
            if slug == active_category or any(a["category"] == slug for w in windows for a in w["apps"])
            or (not all_privacy and any(item.category == slug for item in directory_.listings))
        ],
        "category_labels": labels,
    }


def app_profile_view(profile: Listing, snapshot: Mapping[str, Any] | None) -> dict[str, Any]:
    """Rank positions only. Do not aggregate two independently named clients
    into a fabricated rank or identify a product by its unconfirmed traffic."""
    data = directory()
    periods: list[dict[str, Any]] = []
    if profile.tier == "observed" or profile.confirmed:
        encrypted = directory_view(snapshot)
        overall = directory_view(snapshot, all_privacy=True)
        for enc, total in zip(encrypted["windows"], overall["windows"], strict=True):
            periods.append({
                "name": enc["name"],
                "label": enc["label"],
                "encrypted": [a["rank"] for a in enc["apps"] if a["profile"] == profile],
                "overall": [a["rank"] for a in total["apps"] if a["profile"] == profile],
            })
        if not encrypted["available"] or not overall["available"]:
            periods = []
    return {
        "app": profile, "periods": periods, "category": dict(data.categories)[profile.category],
        "related": [p for p in data.profiles.values()
                    if p.category == profile.category and p.slug != profile.slug][:5],
    }
