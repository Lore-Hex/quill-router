"""Workspace access gate for limited Pool (token auction) rollouts.

Kept free of heavy imports (no ``psycopg``, ``psycopg_pool``, or control-plane
modules) so routes and other surfaces can check the allow list before touching
the exchange database.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from trusted_router.config import Settings


def workspace_allowed(settings: Settings, workspace_id: str) -> bool:
    """Return True when Pool is open to every workspace or lists ``workspace_id``."""
    allowed = settings.auction_allowed_workspace_ids
    return not allowed or workspace_id in allowed


def selling_allowed(settings: Settings, provider: str, workspace_id: str) -> bool:
    """Return True when ``workspace_id`` may create or turn on an offer of ``provider``'s.

    Pool being open to a workspace lets it buy. Selling also needs the provider
    to be listed, and an empty list lets nobody sell.
    """
    return provider in settings.auction_selling_provider_slugs and workspace_allowed(
        settings, workspace_id
    )
