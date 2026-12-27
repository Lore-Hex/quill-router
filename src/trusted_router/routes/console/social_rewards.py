"""Authenticated, same-origin social reward status and promotional grants."""
from __future__ import annotations

import logging
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from trusted_router.acquisition import log_browser_funnel_event, track_console
from trusted_router.auth import SettingsDep
from trusted_router.config import Settings
from trusted_router.domains import same_control_origin
from trusted_router.routes.console._shared import ConsoleDep
from trusted_router.social_rewards import claim, require_offer, status
from trusted_router.social_rewards_limits import enforce_social_reward_rate_limit
from trusted_router.storage import STORE

log = logging.getLogger(__name__)

_HEADERS = {"Cache-Control": "private, no-store", "Vary": "Cookie"}


class ActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["github", "x_trustedrouter", "x_founder", "linkedin", "youtube"]


class ObservationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event: Literal["social_rewards_invitation_viewed", "social_rewards_opened", "social_reward_clicked"]
    placement: Literal["api_key_setup", "first_request_success", "credits", "console_fallback"]
    action: Literal["github", "x_trustedrouter", "x_founder", "linkedin", "youtube"] | None = None
    observation_id: UUID


def _track(request: Request, event: str) -> None:
    try:
        log_browser_funnel_event(request, event)
    except Exception:  # noqa: BLE001 - telemetry must not affect the offer.
        log.warning("social_rewards.telemetry_failed", exc_info=True)


def _same_origin(request: Request, settings: Settings) -> None:
    if not same_control_origin(request, settings):
        raise HTTPException(403, "Same-origin request required.")


def register(app: FastAPI) -> None:
    @app.post("/console/social-rewards/observe")
    def reward_observe(
        request: Request, body: ObservationRequest, ctx: ConsoleDep, settings: SettingsDep,
    ) -> JSONResponse:
        _same_origin(request, settings)
        require_offer(ctx.user.id, settings)
        if (body.event == "social_reward_clicked") != (body.action is not None):
            raise HTTPException(422, "Action is required only for platform clicks.")
        track_console(request, settings, ctx.user.id, body.event,
                      placement=body.placement, action=body.action or "",
                      observation_id=str(body.observation_id))
        return JSONResponse({"recorded": True}, headers=_HEADERS)

    @app.get("/console/social-rewards")
    def reward_status(ctx: ConsoleDep, settings: SettingsDep) -> JSONResponse:
        return JSONResponse(status(ctx.user.id, settings), headers=_HEADERS)

    @app.post("/console/social-rewards/claim")
    def reward_claim(
        request: Request, body: ActionRequest, ctx: ConsoleDep, settings: SettingsDep,
    ) -> JSONResponse:
        _same_origin(request, settings)
        require_offer(ctx.user.id, settings)
        enforce_social_reward_rate_limit(ctx.user.id, settings)
        return JSONResponse(claim(ctx.user.id, body.action, settings), headers=_HEADERS)

    @app.post("/console/social-rewards/shown")
    def reward_shown(request: Request, ctx: ConsoleDep, settings: SettingsDep) -> JSONResponse:
        _same_origin(request, settings)
        require_offer(ctx.user.id, settings)
        show_now = STORE.dismiss_social_rewards(ctx.user.id)
        if show_now:
            _track(request, "social_rewards_exposed")
        return JSONResponse({**status(ctx.user.id, settings), "show_now": show_now}, headers=_HEADERS)

    @app.post("/console/social-rewards/dismiss")
    def reward_dismiss(request: Request, ctx: ConsoleDep, settings: SettingsDep) -> JSONResponse:
        _same_origin(request, settings)
        # Dismissal still works while issuance is switched off.
        STORE.dismiss_social_rewards(ctx.user.id)
        return JSONResponse(status(ctx.user.id, settings), headers=_HEADERS)
