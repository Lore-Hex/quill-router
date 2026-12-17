"""Entries for the console's Cmd+K search.

The console reuses the public site's search dialog (static/site-chrome.js).
On console pages it also lists console pages, actions and docs guides, and
for workspace managers the workspace's API keys. This module builds that
list from the same flags the sidebar uses, so search never offers a page
the sidebar hides.
"""

from __future__ import annotations

from typing import Any, TypedDict


class SearchEntry(TypedDict):
    group: str
    title: str
    href: str
    keywords: str


def _entry(group: str, title: str, href: str, keywords: str = "") -> SearchEntry:
    return {"group": group, "title": title, "href": href, "keywords": keywords}


def _docs_entries() -> list[SearchEntry]:
    # Lazy import: dashboard imports the console views at call time.
    from trusted_router.dashboard import PUBLIC_PAGES
    from trusted_router.homepage import fill_catalog_claim

    entries = [
        _entry("Docs", "API reference", "/docs/api", "openapi endpoints rest"),
        _entry("Docs", "Trust and end-to-end encryption", "/trust", "e2ee attestation privacy hipaa"),
    ]
    for slug, page in PUBLIC_PAGES.items():
        if slug == "docs" or slug.startswith("docs/"):
            # Titles plus slug words keep the per-page data small; descriptions would add ~5 KB.
            entries.append(_entry("Docs", fill_catalog_claim(page.title), f"/{slug}", slug.replace("/", " ").replace("-", " ")))
    return entries


def console_search_payload(
    *,
    can_manage: bool,
    pool_enabled: bool,
    provider_mode: bool = False,
) -> dict[str, Any]:
    """The search data embedded in console/_layout.html."""
    entries: list[SearchEntry] = []
    if not provider_mode:
        entries += [
            _entry("Console", "API Keys", "/console/api-keys", "keys tokens sk-tr"),
            _entry("Console", "Credits", "/console/credits", "billing balance payment"),
            _entry("Console", "Observability", "/console/activity", "activity usage logs requests spend"),
        ]
        if pool_enabled:
            entries.append(_entry("Console", "Pool", "/console/pool", "orders exchange"))
        entries += [
            _entry("Console", "Authorized Apps", "/console/authorized-apps", "oauth connected apps"),
            _entry("Console", "BYOK", "/console/byok", "bring your own key provider credentials"),
            _entry("Console", "Routing", "/console/routing", "regions rollover fallback"),
            _entry("Console", "Broadcast", "/console/broadcast", "traces export observability"),
            _entry("Console", "Settings", "/console/settings", "workspace members origin western"),
        ]
    entries += [
        _entry("Console", "Preferences", "/console/account/preferences", "account profile"),
        _entry("Console", "Verification", "/console/account/verification", "identity account"),
    ]
    if can_manage and not provider_mode:
        entries += [
            _entry("Actions", "Create API key", "/console/api-keys#new-api-key", "new key"),
            _entry(
                "Actions",
                "Create management key",
                "/console/api-keys#management-keys",
                "admin key",
            ),
            _entry("Actions", "Add credits", "/console/credits#credits-add-title", "top up buy pay"),
        ]
    entries += _docs_entries()
    return {
        "entries": entries,
        # Managers can list keys through the session-authenticated API.
        # Members can't, so their search simply has no key results.
        "keys_url": "/v1/keys?limit=200&include_disabled=true"
        if can_manage and not provider_mode
        else None,
    }
