"""/console/welcome — one-time key reveal landing for first sign-in."""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response

from trusted_router.acquisition import onboarding_exposure, request_attribution
from trusted_router.auth import SettingsDep
from trusted_router.money import MICRODOLLARS_PER_DOLLAR, format_money_display
from trusted_router.routes.console._shared import ConsoleDep, render
from trusted_router.routes.oauth import PENDING_REVEAL_COOKIE
from trusted_router.typed_balance import live_credit_summary

logger = logging.getLogger(__name__)

# Approximate billed cost of one Opensky request (a screenshot plus text) on its
# default model, Claude Haiku 5.5, in December 2026. Re-measure if the model's
# price changes.
OPENSKY_REQUEST_MICRODOLLARS = 760


def came_from_opensky(request: Request) -> bool:
    """True when the visitor followed Opensky's tagged "get a key" link."""
    context = request_attribution(request)
    return context is not None and context.last_touch.get("utm_source") == "opensky"


def opensky_requests(microdollars: int) -> int:
    """About how many Opensky requests an amount covers, rounded down to two digits."""
    count = max(microdollars, 0) // OPENSKY_REQUEST_MICRODOLLARS
    step = 10 ** max(len(str(count)) - 2, 0)
    return count // step * step


def register(app: FastAPI) -> None:
    @app.get("/console/welcome")
    def console_welcome(
        request: Request,
        ctx: ConsoleDep,
        settings: SettingsDep,
        first: int | None = None,
    ) -> Response:
        # Keep the one-time key available even when the optional balance read fails.
        # Share this snapshot with the header rather than making a second read.
        balance_known = True
        try:
            summary = live_credit_summary(ctx.workspace.id)
        except Exception as exc:
            logger.warning("Welcome balance unavailable: %s", type(exc).__name__)
            summary = None
            balance_known = False
        available = summary["available"] if summary else 0
        # `tr_pending_reveal` is the short-lived one-shot cookie set by
        # the OAuth callback right before its 302 here. It carries the
        # raw API key minted during STORE.signup(). We read it ONCE,
        # render it, and clear it on the response. The path scope
        # (/console/welcome) prevents it from echoing on any other URL,
        # and clearing it means a refresh of this page after the reveal
        # falls through to the static "already displayed" copy — the
        # exact one-shot semantics the panel-head text advertises.
        revealed_key: str | None = None
        clear_pending_reveal = False
        if first is not None:
            cookie_value = request.cookies.get(PENDING_REVEAL_COOKIE)
            if cookie_value:
                revealed_key = cookie_value
                clear_pending_reveal = True
        cell = ''
        opensky = bool(revealed_key) and came_from_opensky(request)
        if revealed_key and not opensky and balance_known and available > 0:
            cell = onboarding_exposure(request, user_id=ctx.user.id, workspace_id=ctx.workspace.id, record=False)
        response = HTMLResponse(render(
            "console/welcome_opensky.html" if opensky else "console/welcome.html",
            settings=settings,
            ctx=ctx,
            active="api-keys",
            page_title="Connect Opensky" if opensky else "Make your first API call",
            page_subtitle=(
                "Copy your key, paste it into Opensky, then add credit."
                if opensky else "Save your key, confirm it works, then connect your app."
            ),
            balance_requests=opensky_requests(available),
            five_dollar_requests=opensky_requests(5 * MICRODOLLARS_PER_DOLLAR),
            revealed_key=revealed_key,
            workspace_name=ctx.workspace.name,
            # The raw amount selects the appropriate next step without
            # advertising the account-creation grant.
            trial_credit_microdollars=available,
            credit_balance_known=balance_known,
            credits_available=format_money_display(available) if balance_known else None,
            credits_empty=available <= 0,
            can_run_first_call=balance_known and available > 0,
            onboarding_cell=cell,
            # Only owners and admins can create keys (the create panel is not
            # rendered for members), so members are not sent to it.
            can_manage=ctx.can_manage,
        ), headers={"Cache-Control": "private, no-store"})
        if cell:
            onboarding_exposure(request, user_id=ctx.user.id, workspace_id=ctx.workspace.id)
        if clear_pending_reveal:
            # Delete cookie with the same path it was set with — otherwise
            # the browser keeps the original and the next refresh re-reveals
            # the key (defeats the one-shot guarantee).
            response.delete_cookie(
                key=PENDING_REVEAL_COOKIE,
                path="/console/welcome",
                secure=settings.environment.lower() not in {"local", "test"},
                samesite="lax",
            )
        return response
