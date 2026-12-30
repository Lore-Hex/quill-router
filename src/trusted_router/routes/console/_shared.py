"""Shared dependencies for every console page.

`require_console_context` is the FastAPI dependency that gates every
console route on an active session cookie. `_render` fans out the
common template variables (workspaces, current_workspace, navigation
hint) so each per-page handler stays focused on the page's own data.

Splitting these out of the per-page files keeps each page module
short and lets the package's __init__.py wire pages together without
re-importing helpers.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, Request

from trusted_router.auth import SESSION_COOKIE_NAME, SettingsDep
from trusted_router.config import Settings
from trusted_router.console_search import console_search_payload
from trusted_router.dashboard import _static_version
from trusted_router.domains import request_api_base_url, safe_next_path
from trusted_router.gift_catalog import PATH as GIFT_PATH
from trusted_router.gift_catalog import VALUE_STRINGS as GIFT_VALUES
from trusted_router.money import format_money_display
from trusted_router.request_limits import enforce_authenticated_rate_limit
from trusted_router.services.checkout_returns import PAYPAL_CAPTURE_PATH
from trusted_router.services.paused_topup import paused_notice
from trusted_router.storage import (
    STORE,
    AuthSession,
    User,
    Workspace,
)
from trusted_router.typed_balance import live_credit_summary
from trusted_router.views import render_template

logger = logging.getLogger(__name__)

_PLAIN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class ConsoleContext:
    """Resolved per-request identity for console pages. The session must be
    `state="active"`; pending wallet sessions don't see the console."""

    user: User
    session: AuthSession
    workspace: Workspace
    workspaces: list[Workspace]
    can_manage: bool
    api_base_url: str
    # Every workspace this user may manage; `can_manage` answers for the selected one.
    manageable_workspace_ids: frozenset[str] = frozenset()


def require_console_context(request: Request, settings: SettingsDep) -> ConsoleContext:
    """FastAPI dependency. Resolves the active console session or raises a
    302 redirect to the marketing page so it can pop the sign-in modal."""
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    context = (
        STORE.session_auth_context(cookie_token, requested_workspace_id=None)
        if cookie_token
        else None
    )
    if context is None or context.session.state != "active":
        if request.method == "GET" and request.url.path == GIFT_PATH:
            amount = request.query_params.get("amount")
            target = GIFT_PATH + (f"?amount={amount}" if amount in GIFT_VALUES else "")
            raise HTTPException(status_code=302, headers={
                "Location": "/?" + urlencode({"reason": "signin", "next": target}),
            })
        if request.method == "GET" and request.url.path == PAYPAL_CAPTURE_PATH:
            # The buyer has approved the order but PayPal charges them only when
            # this page captures it. An API checkout can return to a browser with
            # no session, so keep the order and its workspace across the sign-in.
            # The capture still checks that the order belongs to a workspace of
            # the user who signs in.
            kept = {
                name: value
                for name in ("workspace", "token")
                if _PLAIN_ID.fullmatch(value := request.query_params.get(name) or "")
            }
            # A workspace that cannot be kept is never dropped in silence: the
            # order would then be tried for whichever workspace is selected.
            if "token" in kept and ("workspace" in kept or "workspace" not in request.query_params):
                target = f"{PAYPAL_CAPTURE_PATH}?{urlencode(kept)}"
                raise HTTPException(status_code=302, headers={
                    "Location": "/?" + urlencode({"reason": "signin", "next": target}),
                })
        raise HTTPException(status_code=302, headers={"Location": "/?reason=signin"})
    session = context.session
    user = context.user
    if user is None:
        raise HTTPException(status_code=302, headers={"Location": "/?reason=signin"})
    enforce_authenticated_rate_limit(
        request,
        settings,
        credential_kind="session",
        stable_subject=session.lookup_hash,
    )
    workspaces = list(context.workspaces)
    if not workspaces:
        raise HTTPException(status_code=302, headers={"Location": "/?reason=signin"})
    workspace = _selected_console_workspace(session, workspaces)
    return ConsoleContext(
        user=user,
        session=session,
        workspace=workspace,
        workspaces=workspaces,
        can_manage=workspace.id in context.management_workspace_ids,
        api_base_url=request_api_base_url(request, settings),
        manageable_workspace_ids=frozenset(context.management_workspace_ids),
    )


ConsoleDep = Annotated[ConsoleContext, Depends(require_console_context)]


def require_manager(ctx: ConsoleContext) -> None:
    """Refuse a console action that needs the owner or admin role.

    The API gates the same actions with ``ManagementPrincipal``. A console
    route that checks only membership lets a plain member do what the API
    refuses them, so every manager-only console action calls this first.
    """
    if not ctx.can_manage:
        raise HTTPException(status_code=403, detail="Requires workspace manager role")


def header_credit_summary(workspace_id: str) -> dict[str, str | bool | None]:
    """Optional display only. A failed read must not undo a successful redemption."""
    try:
        summary = live_credit_summary(workspace_id)
    except Exception as exc:
        logger.warning("Console header balance unavailable: %s", type(exc).__name__)
        return {"credits_available": None}
    available = summary["available"] if summary else 0
    return {"credits_available": format_money_display(available), "credits_empty": available <= 0}


def render(
    template: str,
    *,
    settings: Settings,
    ctx: ConsoleContext,
    **context: Any,
) -> str:
    """Render a console page with one authoritative workspace context.

    Requiring ``ctx`` prevents pages from using the selected workspace for
    their data while accidentally rendering the first workspace in the
    shared selector.
    """
    active = str(context.get("active") or "")
    if "credits_available" not in context:
        # Reuse the Credits helper: on Spanner this reads credit metadata plus
        # bounded typed shards. Credits supplies its summary to avoid duplicate reads.
        context.update(header_credit_summary(ctx.workspace.id))
    context.setdefault("pool_enabled", settings.auction_enabled)
    if "console_search" not in context:
        context["console_search"] = console_search_payload(
            can_manage=ctx.can_manage,
            pool_enabled=bool(context["pool_enabled"]),
            provider_mode=bool(context.get("provider_mode")),
        )
    return render_template(
        template,
        # Every console stylesheet and script must change URL with the release.
        # Omitting this silently selects the templates' permanent v=local URL.
        static_version=_static_version(settings),
        api_base_url=context.pop("api_base_url", ctx.api_base_url),
        user=ctx.user,
        user_email=ctx.user.email,
        workspace=ctx.workspace,
        workspaces=ctx.workspaces,
        current_workspace=ctx.workspace,
        current_workspace_id=ctx.workspace.id,
        console_next_path=_console_path_for_active(active),
        paused_notice=paused_notice(ctx.workspace, ctx.user),
        **context,
    )


money = format_money_display


def _selected_console_workspace(
    session: AuthSession, workspaces: list[Workspace]
) -> Workspace:
    if session.workspace_id:
        for workspace in workspaces:
            if workspace.id == session.workspace_id:
                return workspace
    return workspaces[0]


def _console_path_for_active(active: str) -> str:
    return {
        "api-keys": "/console/api-keys",
        "authorized-apps": "/console/authorized-apps",
        "byok": "/console/byok",
        "earnings": "/console/earnings",
        "routing": "/console/routing",
        "activity": "/console/activity",
        "pool": "/console/pool",
        "broadcast": "/console/broadcast",
        "settings": "/console/settings",
        "credits": "/console/credits",
        "preferences": "/console/account/preferences",
        "verification": "/console/account/verification",
    }.get(active, "/console/api-keys")


def safe_console_next(next_path: str) -> str:
    safe = safe_next_path(next_path)
    return safe if safe and safe.startswith("/console/") else "/console/api-keys"
