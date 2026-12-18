"""Shared Jinja2 environment for the route modules.

Every route module that renders HTML imports `render_template` from
here so we have one Jinja env, one search path, and consistent
autoescape behaviour. Adding a new auth/console/marketing page is just
dropping a `.html` under templates/ — no per-module Jinja boilerplate.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from functools import lru_cache
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from trusted_router.content_handling import CONTENT_HANDLING_CLAIM
from trusted_router.middleware import current_csp_nonce
from trusted_router.money import STARTER_CREDIT_OFFER
from trusted_router.provider_branding import provider_logo_url
from trusted_router.public_catalog_aliases import provider_page_slug
from trusted_router.seo_meta import provider_link_rel, seo_meta_description, seo_title

TEMPLATES_DIR = Path(__file__).parent / "templates"


@lru_cache(maxsize=1)
def _auth_styles_version() -> str:
    # Auth routes do not receive the dashboard's release context. Fingerprint
    # every sheet the auth pages load once per process so immutable CSS URLs
    # change with their bytes.
    from trusted_router.brand_theme import brand_theme

    static_dir = Path(__file__).parent / "static"
    # Every asset auth/_base.html versions with this fingerprint.
    sheets = [
        "fonts/pelikan.css",
        "tokens.css",
        "brand.css",
        "auth.css",
        "charter.css",
        "content-layout.css",
        "content-layout.js",
    ]
    if brand_theme() == "nyte":
        sheets += ["nyte-page.js", "nyte-theme.css"]
    content = b"".join((static_dir / name).read_bytes() for name in sheets)
    return hashlib.sha256(content).hexdigest()[:16]


def _format_uptime(value: float | None, decimals: int = 4) -> str:
    """Render an uptime percentage. Caps display at "99.99%" — claiming
    a literal 100.0000% with a few hundred probe samples behind it is
    overconfident; "99.99%+" reads honest, matches what
    status.anthropic.com / status.github.com surface, and stops the eye
    from interpreting "100%" as a guarantee.

    Threshold is `>= 99.995` so values that would round to 100 at 4
    decimals of precision get the cap; anything that actually rounds
    below that shows its real number."""
    if value is None:
        return "n/a"
    if value >= 99.995:
        return ">99.99%"
    return f"{value:.{decimals}f}%"


def _format_datetime_iso(value: int | float | str | None) -> str:
    """Render a Unix timestamp (or ISO string passthrough) as a compact
    human-readable date. Used by the credits-page payment-history table
    so a row like `created=1779582083` displays as `2026-05-24 01:01 UTC`.

    Pass-through behavior for strings means we can wire this to anything
    that's already iso-formatted server-side (e.g. last_auto_refill_at)
    without converting first.
    """
    if value is None or value == "":
        return "—"
    if isinstance(value, str):
        return value  # already iso-formatted
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return "—"
    return dt.datetime.fromtimestamp(ts, tz=dt.UTC).strftime("%Y-%m-%d %H:%M UTC")


def _timestamp(value: object) -> dt.datetime | None:
    """A Unix timestamp (int or float) as an aware datetime; anything else
    (None, strings, booleans) is "unknown"."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return dt.datetime.fromtimestamp(value, tz=dt.UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _format_datetime_date(value: object) -> str:
    """Render a Unix timestamp as a short date, `May 24, 2026`, for the
    Credits page payment list; the machine-readable form is beside it."""
    moment = _timestamp(value)
    if moment is None:
        return "—"
    return f"{moment.strftime('%b')} {moment.day}, {moment.year}"


def _format_datetime_iso8601(value: object) -> str:
    """Render a Unix timestamp as a `<time datetime>` value in UTC."""
    moment = _timestamp(value)
    if moment is None:
        return ""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _on_demand_model_count() -> int:
    from trusted_router.featherless_on_demand import directory

    try:
        return len(directory()[1])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # A missing or malformed weekly snapshot must not block a one-time key reveal.
        return 0


@lru_cache(maxsize=1)
def _env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        autoescape=select_autoescape(["html"]),
        keep_trailing_newline=True,
    )
    from trusted_router.services.stripe_outcome_log import valid_checkout_cents

    env.filters["uptime_pct"] = _format_uptime
    env.filters["checkout_cents"] = valid_checkout_cents
    env.filters["datetime_iso"] = _format_datetime_iso
    env.filters["datetime_date"] = _format_datetime_date
    env.filters["datetime_iso8601"] = _format_datetime_iso8601
    env.filters["seo_title"] = seo_title
    env.filters["provider_link_rel"] = provider_link_rel
    env.filters["seo_meta_description"] = seo_meta_description
    env.globals["provider_logo_url"] = provider_logo_url
    env.globals["provider_page_slug"] = provider_page_slug
    env.globals["content_handling_claim"] = CONTENT_HANDLING_CLAIM
    env.globals["starter_credit_offer"] = STARTER_CREDIT_OFFER
    # Callable, not a value: this env is lru_cached and shared across
    # requests, so it must read the per-request ContextVar at render time.
    env.globals["csp_nonce"] = current_csp_nonce
    # Shared header (public/_nav.html): live catalog size and lab icons.
    from trusted_router.homepage import live_model_count, public_catalog_claim, publisher_icons

    env.globals["live_model_count"] = live_model_count
    env.globals["public_catalog_claim"] = public_catalog_claim
    env.globals["on_demand_model_count"] = _on_demand_model_count
    env.globals["publisher_icons"] = publisher_icons
    env.globals["auth_styles_version"] = _auth_styles_version
    from trusted_router.brand_theme import brand_og_alt, brand_og_image, brand_theme

    env.globals["brand_theme"] = brand_theme
    env.filters["brand_og"] = brand_og_image
    env.filters["brand_og_alt"] = brand_og_alt
    return env


def render_template(name: str, **context: Any) -> str:
    return _env().get_template(name).render(**context)
