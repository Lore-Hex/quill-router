"""/console/welcome — one-time key reveal landing for first sign-in."""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response

from trusted_router.acquisition import onboarding_exposure
from trusted_router.auth import SettingsDep
from trusted_router.first_call_model import (
    DEFAULT_FIRST_CALL_MODEL,
    first_call_model,
    live_check_model,
)
from trusted_router.money import format_money_display
from trusted_router.routes.console._shared import ConsoleDep, render
from trusted_router.routes.oauth import PENDING_REVEAL_COOKIE
from trusted_router.typed_balance import live_credit_summary

logger = logging.getLogger(__name__)


def register(app: FastAPI) -> None:
    @app.get("/console/welcome")
    def console_welcome(
        request: Request,
        ctx: ConsoleDep,
        settings: SettingsDep,
        first: int | None = None,
        model: str | None = None,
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
        # `model` names the model page the sign-up began on (routes/oauth.py).
        # Only a catalog id that new credit can call gets past this.
        chosen_model = first_call_model(model)
        cell = ''
        if revealed_key and balance_known and available > 0:
            cell = onboarding_exposure(request, user_id=ctx.user.id, workspace_id=ctx.workspace.id, record=False)
        response = HTMLResponse(render(
            "console/welcome.html",
            settings=settings,
            ctx=ctx,
            active="api-keys",
            page_title="Make your first API call",
            page_subtitle="Save your key, confirm it works, then connect your app.",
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
            chosen_model=chosen_model,
            sample_model=chosen_model or DEFAULT_FIRST_CALL_MODEL,
            live_check_model=live_check_model(chosen_model, available),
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
