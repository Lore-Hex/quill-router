"""Hosted gift checkout, private order history and bearer redemption."""
from __future__ import annotations

import stripe
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from trusted_router.auth import SettingsDep
from trusted_router.billing_policy import is_wallet_only_user
from trusted_router.config import Settings
from trusted_router.domains import request_control_origin
from trusted_router.gift_catalog import PATH, VALUE_STRINGS, gift_products
from trusted_router.routes.console._shared import (
    ConsoleContext,
    ConsoleDep,
    header_credit_summary,
    render,
)
from trusted_router.routes.console.social_rewards import _same_origin
from trusted_router.services import gift_cards as gifts
from trusted_router.storage import STORE

_PRIVATE = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "same-origin",
    "X-Robots-Tag": "noindex, nofollow",
    "Vary": "Cookie",
}


def _guard(
    request: Request, ctx: ConsoleContext, settings: Settings, workspace: str, action: str,
) -> None:
    if not gifts.enabled(settings):
        raise HTTPException(404)
    _same_origin(request, settings)
    if workspace != ctx.workspace.id:
        raise HTTPException(409, "Workspace changed. Reload gift cards before continuing.")
    hit = STORE.hit_rate_limit(
        namespace=f"gift_{action}", subject=ctx.user.id, limit=20, window_seconds=600,
    )
    if not hit.allowed:
        raise HTTPException(429, "Too many gift card attempts. Try again later.")


def register(app: FastAPI) -> None:
    @app.get("/console/gift-cards", include_in_schema=False)
    def gift_page(
        ctx: ConsoleDep, settings: SettingsDep, amount: str = "", after: str = "",
        receipt: str = "", error: str = "",
    ) -> Response:
        available = gifts.enabled(settings)
        owner = ctx.workspace.owner_user_id == ctx.user.id
        purchases: list[tuple[gifts.Purchase, bool]] = []
        cursor = ""
        history_error = False
        customer = ""
        ready = False
        user = ctx.user
        if available and owner:
            user, _ = gifts.active_owner(ctx.user.id, ctx.workspace.id)
            account = STORE.get_credit_account(ctx.workspace.id)
            if account and account.stripe_customer_id:
                customer = account.stripe_customer_id
                ready = bool(account.stripe_payment_method_id)
                try:
                    purchases, cursor = gifts.history(settings, user.id, ctx.workspace.id, customer, after)
                except (stripe.StripeError, gifts.Unavailable):
                    history_error = True
        products = []
        verified = user.identity_verified and not is_wallet_only_user(user)
        if settings.gift_card_sales_enabled and owner and verified and ready:
            products = gift_products(settings)
            for product in products:
                product["order"] = gifts.quote(
                    settings, user.id, ctx.workspace.id, customer, product["face_usd"],
                )
        return HTMLResponse(render(
            "console/gift_cards.html", settings=settings, ctx=ctx, active="credits",
            page_title="Gift cards", owner=owner, sales=settings.gift_card_sales_enabled,
            available=available, verified=verified, ready=ready,
            products=products, selected=int(amount) if amount in VALUE_STRINGS else 25,
            purchases=purchases, cursor=cursor, older=bool(after), history_error=history_error,
            receipt=receipt, returned=bool(receipt), checkout_error=error,
        ), headers=_PRIVATE)

    @app.post("/console/gift-cards/checkout", include_in_schema=False)
    def buy_gift(
        request: Request, ctx: ConsoleDep, settings: SettingsDep,
        workspace: str = Form(""), selection: str = Form(""),
    ) -> Response:
        _guard(request, ctx, settings, workspace, "checkout")
        amount, _, order = selection.partition(".")
        if amount not in VALUE_STRINGS:
            raise HTTPException(400, "Choose a gift card amount.")
        try:
            url = gifts.checkout(
                settings, ctx.user.id, workspace, int(amount), order,
                request_control_origin(request, settings),
            )
        except (gifts.PaymentMethodRequired, gifts.CheckoutLimit) as exc:
            if "text/html" not in request.headers.get("accept", ""):
                raise
            reason = "payment_method" if isinstance(exc, gifts.PaymentMethodRequired) else "limit"
            url = f"{PATH}?amount={amount}&error={reason}"
        except (gifts.Unavailable, stripe.StripeError):
            url = PATH + "?error=checkout"
        return RedirectResponse(url, status_code=303, headers=_PRIVATE)

    @app.post("/console/gift-cards/reveal", include_in_schema=False)
    def reveal_gift(
        request: Request, ctx: ConsoleDep, settings: SettingsDep,
        workspace: str = Form(""), intent: str = Form(""),
    ) -> Response:
        _guard(request, ctx, settings, workspace, "reveal")
        try:
            code = gifts.reveal(settings, ctx.user.id, workspace, intent)
        except (gifts.Unavailable, stripe.StripeError):
            return JSONResponse({"error": "Card unavailable. Refresh your purchases."}, 409, headers=_PRIVATE)
        return JSONResponse({"code": code}, headers=_PRIVATE)

    @app.post("/console/gift-cards/redeem", include_in_schema=False)
    def redeem_gift(
        request: Request, ctx: ConsoleDep, settings: SettingsDep,
        workspace: str = Form(""), gift_code: str = Form(""),
    ) -> Response:
        _guard(request, ctx, settings, workspace, "redeem")
        try:
            amount = gifts.redeem(settings, ctx.user.id, workspace, gift_code)
        except gifts.Unavailable:
            return JSONResponse({"error": "That code is invalid, unavailable or already redeemed."},
                                409, headers=_PRIVATE)
        except stripe.StripeError:
            return JSONResponse({"error": "Payment verification unavailable. Try again later."},
                                503, headers=_PRIVATE)
        return JSONResponse({"redeemed_usd": amount, **header_credit_summary(workspace)}, headers=_PRIVATE)
