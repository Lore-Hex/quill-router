"""/console/api-keys — list, create, and manage API keys for the current
workspace: one-shot reveal on create, budgets (lifetime + daily/weekly/monthly
windows), disable/enable, and delete (disabled keys only — disabling first
stops new authorizes so in-flight typed holds drain before the row goes away).
All mutations are form POSTs -> 303 redirects with ?saved=/?error= flash params
(the console's no-JS pattern)."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from trusted_router.acquisition import track_console
from trusted_router.auth import SettingsDep
from trusted_router.errors import assert_workspace_billing_active
from trusted_router.identity_gate import (
    IDENTITY_REQUIRED_MESSAGE,
    require_identity_for_key_creation,
)
from trusted_router.money import dollars_to_microdollars, key_limit_dollars, microdollars_to_decimal
from trusted_router.routes.console._shared import ConsoleContext, ConsoleDep, money, render
from trusted_router.routes.console.social_rewards import _same_origin
from trusted_router.spend_windows import WINDOWS, suggested_window_limits
from trusted_router.storage import STORE, ApiKey, ApiKeyUsageSnapshot
from trusted_router.storage_key_patch import (
    STRICT_FIRST_LIMIT_MESSAGE,
    StrictKeyFirstLimit,
    has_spend_limit,
)

_FLASH = {
    "saved:limit": ("success", "Budgets saved."),
    "saved:disabled": ("success", "Key disabled — it can no longer authorize requests."),
    "saved:enabled": ("success", "Key enabled."),
    "saved:deleted": ("success", "Key deleted."),
    "error:limit": ("error", "Budgets must be non-negative dollar amounts."),
    "error:identity-required": ("error", IDENTITY_REQUIRED_MESSAGE),
    "error:delete-active": ("error", "Disable the key first, then delete it."),
    "error:strict-first-limit": ("error", STRICT_FIRST_LIMIT_MESSAGE),
    "error:management-confirmation": (
        "error", "Confirm the management-key permissions before creating a key.",
    ),
}

_HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "same-origin"}


def _identity_checked_workspace(ctx: ConsoleContext) -> Any | None:
    """The workspace to mint a key in, or None when the identity gate refuses
    (an owner or creator on a disposable domain without approved identity)."""
    try:
        return require_identity_for_key_creation(STORE, ctx.workspace, acting_user=ctx.user)
    except HTTPException as exc:
        if exc.status_code == 403:
            return None
        raise


def _management_key_token(ctx: ConsoleContext) -> str:
    # Bind confirmation to both the signed-in session and selected workspace.
    return hmac.new(
        ctx.session.secret_hash.encode(),
        f"management-key:{ctx.session.hash}:{ctx.user.id}:{ctx.workspace.id}".encode(),
        hashlib.sha256,
    ).hexdigest()


def key_list_context(workspace_id: str) -> dict[str, Any]:
    """Keys with usage plus the suggested (not applied) window budgets, for
    every page that shows the key list."""
    return {
        "keys": [_key_view(snapshot) for snapshot in STORE.list_api_keys_with_usage(workspace_id)],
        # Suggested window budgets become input placeholders so users who opt
        # in start from coherent values ($20/$100/$200); empty still means no limit.
        "suggested": {
            window: microdollars_to_decimal(micro)
            for window, micro in suggested_window_limits().items()
        },
    }


def register(app: FastAPI) -> None:
    def _render_page(
        ctx: Any,
        settings: Any,
        *,
        created_key: str | None = None,
        created_management_key: bool = False,
        saved: str | None = None,
        error: str | None = None,
    ) -> Response:
        flash = None
        if saved:
            flash = _FLASH.get(f"saved:{saved}")
        elif error:
            flash = _FLASH.get(f"error:{error}")
        return HTMLResponse(render(
            "console/api_keys.html",
            settings=settings,
            ctx=ctx,
            active="api-keys",
            page_title="API Keys",
            page_subtitle="Long-lived keys for your applications.",
            created_key=created_key,
            created_management_key=created_management_key,
            can_manage=ctx.can_manage,
            management_key_token=_management_key_token(ctx) if ctx.can_manage else None,
            management_form_open=error == "management-confirmation",
            flash=flash,
            **key_list_context(ctx.workspace.id),
        ), headers=_HEADERS)

    @app.get("/console/api-keys")
    def console_api_keys(
        request: Request,
        ctx: ConsoleDep,
        settings: SettingsDep,
        saved: str | None = None,
        error: str | None = None,
    ) -> Response:
        response = _render_page(ctx, settings, saved=saved, error=error)
        track_console(request, settings, ctx.user.id, "console_api_keys_viewed")
        return response

    @app.post("/console/api-keys")
    def console_create_api_key(
        request: Request,
        ctx: ConsoleDep,
        settings: SettingsDep,
        name: str = Form("API key", min_length=1, max_length=120),
        limit: str = Form(""),
        limit_daily: str = Form(""),
        limit_weekly: str = Form(""),
        limit_monthly: str = Form(""),
        budget_alert_only: str = Form(""),
        budget_strict: str = Form(""),
    ) -> Response:
        _same_origin(request, settings)
        # A member who could mint a key with no budget would make every cap a
        # manager sets meaningless; POST /v1/keys needs the same role.
        _require_manager(ctx)
        try:
            limit_microdollars = _parse_limit(limit)
            daily_micro = _parse_limit(limit_daily)
            weekly_micro = _parse_limit(limit_weekly)
            monthly_micro = _parse_limit(limit_monthly)
        except ValueError:
            return RedirectResponse(url="/console/api-keys?error=limit", status_code=303)
        workspace = _identity_checked_workspace(ctx)
        if workspace is None:
            return RedirectResponse(url="/console/api-keys?error=identity-required", status_code=303)
        assert_workspace_billing_active(workspace)  # quiesce: no new keys while paused
        raw, _ = STORE.create_api_key(
            workspace_id=ctx.workspace.id,
            name=name,
            creator_user_id=ctx.user.id,
            management=False,
            limit_microdollars=limit_microdollars,
            limit_daily_microdollars=daily_micro,
            limit_weekly_microdollars=weekly_micro,
            limit_monthly_microdollars=monthly_micro,
            # Omitted checkbox = the shared hard-limit default. Alert-only must be
            # selected explicitly.
            budget_alert_only=_checkbox(budget_alert_only),
            budget_strict=_checkbox(budget_strict),
        )
        return _render_page(ctx, settings, created_key=raw)

    @app.post("/console/api-keys/management")
    def console_create_management_key(
        request: Request,
        ctx: ConsoleDep,
        settings: SettingsDep,
        name: str = Form(..., min_length=1, max_length=120),
        csrf_token: str = Form("", max_length=64),
        acknowledge: str = Form(""),
    ) -> Response:
        _same_origin(request, settings)
        _require_manager(ctx)
        if not hmac.compare_digest(csrf_token.encode(), _management_key_token(ctx).encode()):
            raise HTTPException(403, "Invalid confirmation. Reload the page and try again.")
        if acknowledge != "yes":
            return RedirectResponse(
                "/console/api-keys?error=management-confirmation#management-keys",
                status_code=303, headers=_HEADERS,
            )
        if not name.strip():
            raise HTTPException(400, "A key name is required")
        workspace = _identity_checked_workspace(ctx)
        if workspace is None:
            return RedirectResponse(
                "/console/api-keys?error=identity-required#management-keys",
                status_code=303, headers=_HEADERS,
            )
        assert_workspace_billing_active(workspace)
        raw, _ = STORE.create_api_key(
            workspace_id=ctx.workspace.id,
            name=name.strip(),
            creator_user_id=ctx.user.id,
            management=True,
        )
        return _render_page(ctx, settings, created_key=raw, created_management_key=True)

    @app.post("/console/api-keys/{key_hash}/limit")
    def console_update_api_key_limit(
        request: Request,
        ctx: ConsoleDep,
        settings: SettingsDep,
        key_hash: str,
        limit: str = Form(""),
        limit_daily: str = Form(""),
        limit_weekly: str = Form(""),
        limit_monthly: str = Form(""),
        budget_alert_only: str = Form(""),
    ) -> Response:
        _same_origin(request, settings)
        _require_key(ctx, key_hash, manage=True)
        try:
            patch: dict[str, Any] = {
                "limit_microdollars": _parse_limit(limit),
                "budget_alert_only": _checkbox(budget_alert_only),
            }
            for window, value in (
                ("daily", limit_daily), ("weekly", limit_weekly), ("monthly", limit_monthly),
            ):
                # Empty input = clear the window limit (explicit None).
                patch[f"limit_{window}_microdollars"] = _parse_limit(value)
        except ValueError:
            return RedirectResponse(url="/console/api-keys?error=limit", status_code=303)
        try:
            STORE.update_key(key_hash, patch)
        except StrictKeyFirstLimit:
            return RedirectResponse(url="/console/api-keys?error=strict-first-limit", status_code=303)
        except ValueError:
            return RedirectResponse(
                url="/console/api-keys?error=consolidate_key_usage",
                status_code=303,
            )
        return RedirectResponse(url="/console/api-keys?saved=limit", status_code=303)

    @app.post("/console/api-keys/{key_hash}/disable")
    def console_disable_api_key(
        request: Request, ctx: ConsoleDep, settings: SettingsDep, key_hash: str,
    ) -> Response:
        _same_origin(request, settings)
        _require_key(ctx, key_hash, manage=True)
        STORE.update_key(key_hash, {"disabled": True})
        return RedirectResponse(url="/console/api-keys?saved=disabled", status_code=303)

    @app.post("/console/api-keys/{key_hash}/enable")
    def console_enable_api_key(
        request: Request, ctx: ConsoleDep, settings: SettingsDep, key_hash: str,
    ) -> Response:
        _same_origin(request, settings)
        _require_key(ctx, key_hash, manage=True)
        STORE.update_key(key_hash, {"disabled": False})
        return RedirectResponse(url="/console/api-keys?saved=enabled", status_code=303)

    @app.post("/console/api-keys/{key_hash}/delete")
    def console_delete_api_key(
        request: Request, ctx: ConsoleDep, settings: SettingsDep, key_hash: str,
    ) -> Response:
        _same_origin(request, settings)
        key = _require_key(ctx, key_hash, manage=True)
        # Disable-first, then delete: an ACTIVE key may have in-flight typed
        # holds; deleting it mid-flight strands them (issue #29). Disabling
        # stops new authorizes and the holds settle/drain, making the delete
        # safe in practice.
        if not key.disabled:
            return RedirectResponse(url="/console/api-keys?error=delete-active", status_code=303)
        STORE.delete_key(key_hash)
        return RedirectResponse(url="/console/api-keys?saved=deleted", status_code=303)


def _require_key(ctx: Any, key_hash: str, *, manage: bool = False) -> ApiKey:
    """Ownership check for every mutating route; `manage=True` additionally
    requires the owner or admin role. Every mutating route passes it: a plain
    member must not disable or delete another member's keys (codex #94), nor
    clear, raise or switch to alert-only a budget a manager set to contain
    them. The /v1/keys routes require the same role."""
    key = STORE.get_key_by_hash(key_hash)
    if key is None or key.workspace_id != ctx.workspace.id:
        raise HTTPException(status_code=404, detail="API key not found")
    if manage:
        _require_manager(ctx)
    return key


def _require_manager(ctx: Any) -> None:
    if not STORE.user_can_manage(ctx.user.id, ctx.workspace.id):
        raise HTTPException(status_code=403, detail="Requires workspace manager role")


def _parse_limit(value: str) -> int | None:
    """'' -> None (no limit); a dollar string -> microdollars; negative raises."""
    normalized = value.strip()
    if not normalized:
        return None
    return dollars_to_microdollars(key_limit_dollars(normalized))


def _checkbox(value: str) -> bool:
    """An HTML checkbox posts 'on' when checked, nothing when cleared. The
    budget forms render the Alert-only box checked by default, so a submitted
    form carries 'on' (alert) unless the user unchecks it (hard limit)."""
    return value == "on"


def _key_view(snapshot: ApiKeyUsageSnapshot) -> dict[str, Any]:
    key = snapshot.api_key
    limit_display = "none" if key.limit_microdollars is None else money(key.limit_microdollars)
    window_views = []
    for window in WINDOWS:
        limit_value = getattr(key, f"limit_{window}_microdollars", None)
        window_views.append({
            "name": window,
            "input": "" if limit_value is None else microdollars_to_decimal(limit_value),
            "limit_display": None if limit_value is None else money(limit_value),
            "used_display": (
                money(snapshot.windows.get(window, 0)) if limit_value is not None else None
            ),
        })
    return {
        "hash": key.hash,
        "name": key.name,
        "management": key.management,
        "label": key.label,
        "limit_display": limit_display,
        "limit_input": (
            "" if key.limit_microdollars is None else microdollars_to_decimal(key.limit_microdollars)
        ),
        "usage_display": money(snapshot.usage_microdollars),
        "windows": window_views,
        "budget_alert_only": key.budget_alert_only,
        "budget_strict": key.budget_strict,
        # A strict key with no limit can never gain one (StrictKeyFirstLimit):
        # the budget form is replaced by a note saying so.
        "strict_limitless": key.budget_strict and not has_spend_limit(key),
        "disabled": key.disabled,
    }
