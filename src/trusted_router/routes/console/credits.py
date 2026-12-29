"""/console/credits — credit balance, Stripe checkout, payment-method
setup + management, and auto-refill toggle.

The five POST handlers cover the full Stripe integration surface from
the console UI; each delegates to services/stripe_billing for the
actual API calls so this module stays focused on form parsing + redirects."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any, cast

from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from trusted_router.auth import SettingsDep
from trusted_router.billing_policy import (
    WALLET_EMAIL_ATTACH_PATH,
    is_stablecoin_checkout_method,
    is_wallet_only_user,
)
from trusted_router.config import Settings
from trusted_router.domains import request_control_origin
from trusted_router.errors import api_error
from trusted_router.money import (
    MAX_CHECKOUT_DOLLARS,
    MICRODOLLARS_PER_CENT,
    MICRODOLLARS_PER_DOLLAR,
    MIN_PAYPAL_CHECKOUT_DOLLARS,
    AutoRefillSettingsError,
    check_auto_refill_settings,
    money_pair,
)
from trusted_router.routes.console._shared import (
    ConsoleDep,
    money,
    render,
    require_manager,
)
from trusted_router.schemas import CheckoutRequest
from trusted_router.services import gift_cards
from trusted_router.services.adyen_billing import (
    ADYEN_WEB_CSS_SRI,
    ADYEN_WEB_JS_SRI,
    adyen_web_asset_urls,
    create_adyen_checkout_session,
)
from trusted_router.services.auto_refill import maybe_charge_after_settle
from trusted_router.services.checkout_fees import (
    FEE_RAILS,
    FeeRail,
    rail_fee_rates,
    rail_processing_fee,
    stripe_max_credit_cents,
)
from trusted_router.services.checkout_returns import (
    default_checkout_returns,
)
from trusted_router.services.paused_topup import (
    BILLING_PAUSED_MESSAGE,
    CHECKOUT_GUARD_BILLING_PAUSED,
)
from trusted_router.services.paypal_billing import (
    capture_paypal_order_for_workspace,
    create_paypal_checkout_session,
)
from trusted_router.services.paypal_topup_guard import (
    GUARD_CODE_AMOUNT_CAP,
    GUARD_CODE_DAILY_LIMIT,
    GUARD_CODE_FIRST_TOPUP,
    GUARD_CODE_UNAVAILABLE,
    PAYPAL_DAILY_LIMIT_MESSAGE,
    PAYPAL_FIRST_TOPUP_MESSAGE,
    PAYPAL_UNAVAILABLE_MESSAGE,
    checkout_guard_code,
    paypal_amount_cap_message,
    paypal_workspace_cap_cents,
    show_paypal_phone_prompt,
)
from trusted_router.services.stripe_billing import (
    create_billing_portal_session,
    create_checkout_session,
    create_payment_method_session,
    describe_saved_payment_method,
    list_workspace_payments,
    remove_saved_payment_method,
)
from trusted_router.services.stripe_fees import scale_processing_fee_cents
from trusted_router.services.stripe_radar import CARD_COOLDOWN, CARD_COOLDOWN_MESSAGE
from trusted_router.services.topup_failure_notice import get_active_topup_failure_notice
from trusted_router.signup_gate import (
    CHECKOUT_GUARD_DISPOSABLE_EMAIL,
    DISPOSABLE_EMAIL_BILLING_MESSAGE,
)
from trusted_router.storage import STORE
from trusted_router.typed_balance import live_credit_summary
from trusted_router.types import ErrorType
from trusted_router.verification_gates import identity_funding_remaining
from trusted_router.views import render_template

_PRIVATE_CREDITS_HEADERS = {
    "Cache-Control": "private, no-store",
    "Vary": "Cookie",
    "X-Robots-Tag": "noindex, nofollow",
}

# The Credits page offers three whole-dollar presets plus "Other". $25 is the
# amount people bought most and what identity verification asks for; $200 is
# what larger buyers pick. When the page is opened from identity verification
# the middle preset becomes the remaining lifetime top-up (see
# ``checkout_presets``).
CHECKOUT_PRESET_DOLLARS: tuple[int, int, int] = (5, 25, 200)
CHECKOUT_DEFAULT_PRESET_DOLLARS = 25

# Form value for the preset radio that reveals the free-amount field; the
# dollar amount then arrives in ``other_amount``.
CHECKOUT_OTHER_AMOUNT = "other"

# Which fee rail each payment-method option is priced on. The page ships
# this map with the rates so its preview and the checkout services agree.
CHECKOUT_METHOD_RAILS: dict[str, FeeRail] = {
    "auto": "card",
    "card": "card",
    "paypal": "card",
    "ach": "ach",
    "stablecoin": "stablecoin",
    "adyen": "adyen",
}

# One amber line per redirect code the checkout handlers send back to the page.
_CHECKOUT_ERROR_COPY: dict[str, str] = {
    "invalid_checkout": "Enter a dollar amount with at most two decimals, within the maximum shown for your payment method. Stripe's $10,000 total includes processing fees; PayPal starts at $20.",
    "stablecoin_only": "This account adds credits with USDC only.",
    "paypal_missing_order": "PayPal sent you back without an order to confirm.",
    "paypal_capture_failed": "The PayPal payment failed to complete.",
    "paypal_other_workspace": (
        "This PayPal payment was started for a workspace this account can't manage, "
        "so it was not finished here. Sign in as the person who started it, and start "
        "the payment again if the credit is not there."
    ),
    "checkout_unavailable": "Checkout is temporarily unavailable.",
    # The amount depends on settings, so the line is filled in at render time.
    GUARD_CODE_AMOUNT_CAP: "",
    GUARD_CODE_DAILY_LIMIT: PAYPAL_DAILY_LIMIT_MESSAGE,
    GUARD_CODE_UNAVAILABLE: PAYPAL_UNAVAILABLE_MESSAGE,
    GUARD_CODE_FIRST_TOPUP: PAYPAL_FIRST_TOPUP_MESSAGE,
    CHECKOUT_GUARD_BILLING_PAUSED: BILLING_PAUSED_MESSAGE,
    CARD_COOLDOWN: CARD_COOLDOWN_MESSAGE,
    CHECKOUT_GUARD_DISPOSABLE_EMAIL: DISPOSABLE_EMAIL_BILLING_MESSAGE,
}

# One line per redirect code the auto-refill handler sends back to the page.
_AUTO_REFILL_ERROR_COPY: dict[str, str] = {
    "auto_refill_threshold": (
        "Set the refill amount above the threshold, so one refill lifts the "
        "balance back over it. Auto refill was not changed."
    ),
}


def checkout_fee_schedule(settings: Settings) -> dict[str, Any]:
    """What the page needs to preview a checkout's line items: the option →
    rail map and each rail's ``processing_fee()`` inputs."""
    return {
        "rails": CHECKOUT_METHOD_RAILS,
        "rates": {rail: rail_fee_rates(settings, rail).as_dict() for rail in FEE_RAILS},
        "maximum_cents": {
            method: MAX_CHECKOUT_DOLLARS * 100 if method in {"paypal", "adyen"}
            else stripe_max_credit_cents(settings, rail)
            for method, rail in CHECKOUT_METHOD_RAILS.items()
        },
    }


def checkout_presets(verification_remaining_microdollars: int | None) -> tuple[list[int], int]:
    """Preset dollar amounts and the preselected one.

    Opened from identity verification with ``remaining`` still owed, the
    middle preset becomes that remainder (rounded up to a dollar) and is
    selected, so one tap finishes verification. A remainder within the first
    preset keeps the normal row with the first preset selected; one at or
    above the last preset keeps the row and selects the last preset.
    """
    presets = list(CHECKOUT_PRESET_DOLLARS)
    selected = CHECKOUT_DEFAULT_PRESET_DOLLARS
    if verification_remaining_microdollars and verification_remaining_microdollars > 0:
        remaining_dollars = -(-verification_remaining_microdollars // MICRODOLLARS_PER_DOLLAR)
        if remaining_dollars <= presets[0]:
            selected = presets[0]
        elif remaining_dollars < presets[-1]:
            presets[1] = remaining_dollars
            selected = remaining_dollars
        else:
            selected = presets[-1]
    return presets, selected


def register(app: FastAPI) -> None:
    @app.get("/console/credits")
    def console_credits(
        ctx: ConsoleDep,
        settings: SettingsDep,
        purpose: str = "",
        checkout: str = "",
        error: str = "",
        credited_to: str = "",
    ) -> Response:
        summary = live_credit_summary(ctx.workspace.id)
        # A PayPal return can end here for a member of the selected workspace, so
        # its outcome is shown to everyone, unlike the billing controls.
        balance: dict[str, Any] = {
            "paypal_pending": checkout == "paypal_pending",
            # Compared when the page is shown: the buyer may have switched since.
            "credited_to_other_workspace": (
                checkout == "success"
                and credited_to in ctx.manageable_workspace_ids
                and credited_to != ctx.workspace.id
            ),
            "checkout_error_message": (
                paypal_amount_cap_message(settings.paypal_new_workspace_max_topup_cents)
                if error == GUARD_CODE_AMOUNT_CAP
                else _CHECKOUT_ERROR_COPY.get(error)
            ),
            "gift_cards_enabled": gift_cards.enabled(settings),
            "credits_balance": money(
                summary["total_credits"] - summary["total_usage"] if summary else 0
            ),
            "credits_reserved": money(summary["reserved"] if summary else 0),
            "credits_reserved_nonzero": bool(summary and summary["reserved"] > 0),
            "credits_available": money(summary["available"] if summary else 0),
            "credits_empty": not summary or summary["available"] <= 0,
            "credits_usage": money(summary["total_usage"] if summary else 0),
        }
        if not ctx.can_manage:
            # Members see the balance only. The saved card, payment history,
            # receipts and every billing control are for owners and admins,
            # as GET /v1/credits and the billing API are; none of that data
            # is read or handed to the template here.
            return HTMLResponse(
                render(
                    "console/credits.html",
                    settings=settings,
                    ctx=ctx,
                    active="credits",
                    page_title="Credits",
                    can_manage=False,
                    paypal_retry=False,
                    api_base_url=ctx.api_base_url,
                    **balance,
                ),
                headers=_PRIVATE_CREDITS_HEADERS,
            )
        credit = STORE.get_credit_account(ctx.workspace.id)
        wallet_only_billing = is_wallet_only_user(ctx.user)
        # This local fallback uses only persisted billing metadata. Live
        # PaymentMethod.retrieve + PaymentIntent.search calls are deferred to
        # /stripe-details so Stripe latency cannot delay the authoritative
        # balance above or any of the billing controls below.
        saved_payment_method = _saved_payment_method_fallback(
            credit.stripe_payment_method_id if credit else None
        )
        # Display only. Checkout and verification still do their own checks.
        lifetime = STORE.get_lifetime_topup_microdollars(ctx.user.id, allow_stale=True)
        verification_remaining = identity_funding_remaining(
            ctx.user, ctx.workspace, settings, lifetime
        )
        paypal_enabled = settings.paypal_enabled or settings.environment.lower() in {"local", "test"}
        paypal_phone_prompt = (
            paypal_enabled and not wallet_only_billing
            and show_paypal_phone_prompt(ctx.workspace, ctx.user, settings, lifetime)
        )
        verification_nudge = (
            {
                **money_pair("verification_topup_remaining", verification_remaining),
                "verification_topup_remaining_display": money(verification_remaining),
            }
            if purpose == "identity_verification"
            else {}
        )
        presets, selected_preset = checkout_presets(
            verification_remaining if purpose == "identity_verification" else None
        )
        fee_schedule = checkout_fee_schedule(settings)
        paypal_retry = False
        if error == GUARD_CODE_AMOUNT_CAP and paypal_enabled and not wallet_only_billing:
            # Only prepare the form. A fresh POST still goes through the normal guard.
            cap = paypal_workspace_cap_cents(STORE, ctx.workspace.id, settings, now=datetime.now(UTC))
            balance["checkout_error_message"] = paypal_amount_cap_message(cap)
            if cap % 100 == 0 and MIN_PAYPAL_CHECKOUT_DOLLARS <= cap // 100 < presets[-1]:
                paypal_retry = True
                selected_preset = presets[1] = cap // 100
                fee_schedule["maximum_cents"]["paypal"] = cap
        default_rail = CHECKOUT_METHOD_RAILS["stablecoin" if wallet_only_billing else "auto"]
        default_fee = rail_processing_fee(settings, default_rail, selected_preset * 100)
        selected_microdollars = selected_preset * MICRODOLLARS_PER_DOLLAR
        default_fee_microdollars = default_fee.processing_fee_microdollars
        return HTMLResponse(
            render(
                "console/credits.html",
                settings=settings,
                ctx=ctx,
                active="credits",
                page_title="Credits",
                can_manage=True,
                paypal_retry=paypal_retry,
                checkout_presets=presets,
                checkout_selected_preset=selected_preset,
                checkout_max_credit_dollars=(
                    f"{fee_schedule['maximum_cents']['paypal' if paypal_retry else default_rail] / 100:.2f}"
                ),
                checkout_fee_schedule_json=json.dumps(fee_schedule, separators=(",", ":")),
                checkout_summary={
                    "credit": money(selected_microdollars),
                    "fee": money(default_fee_microdollars),
                    "total": money(selected_microdollars + default_fee_microdollars),
                },
                topup_failure_notice=(
                    get_active_topup_failure_notice(
                        ctx.workspace.id,
                        current_credits_microdollars=summary["total_credits"],
                        wallet_only_billing=wallet_only_billing,
                    )
                    if summary is not None
                    else None
                ),
                verification_topup_line=(
                    purpose == "identity_verification" and verification_remaining > 0
                ),
                **balance,
                auto_refill_error_message=_AUTO_REFILL_ERROR_COPY.get(error),
                auto_refill_enabled=credit.auto_refill_enabled if credit else False,
                auto_refill_threshold_dollars=(
                    credit.auto_refill_threshold_microdollars // 1_000_000
                    if credit and credit.auto_refill_threshold_microdollars
                    else 10
                ),
                auto_refill_amount_dollars=(
                    credit.auto_refill_amount_microdollars // 1_000_000
                    if credit and credit.auto_refill_amount_microdollars
                    else 25
                ),
                has_payment_method=bool(
                    credit
                    and credit.stripe_customer_id
                    and credit.stripe_payment_method_id
                ),
                has_stripe_customer=bool(credit and credit.stripe_customer_id),
                payment_method_pending=bool(
                    credit
                    and credit.stripe_customer_id
                    and not credit.stripe_payment_method_id
                ),
                last_auto_refill_at=credit.last_auto_refill_at if credit else None,
                last_auto_refill_status=(
                    credit.last_auto_refill_status if credit else None
                ),
                paypal_enabled=paypal_enabled,
                paypal_phone_prompt=paypal_phone_prompt,
                paypal_phone_error=paypal_phone_prompt and error == GUARD_CODE_UNAVAILABLE,
                paypal_minimum_dollars=MIN_PAYPAL_CHECKOUT_DOLLARS,
                stripe_paypal_minimum_fee_display=money(
                    scale_processing_fee_cents(
                        settings.checkout_card_fee_minimum_cents,
                        settings.stripe_paypal_fee_multiplier_basis_points,
                    ) * MICRODOLLARS_PER_CENT
                ),
                stripe_ach_maximum_fee_display=money(
                    scale_processing_fee_cents(
                        settings.stripe_ach_fee_max_cents,
                        settings.stripe_paypal_fee_multiplier_basis_points,
                    ) * MICRODOLLARS_PER_CENT
                ),
                adyen_enabled=settings.adyen_checkout_ready,
                wallet_only_billing=wallet_only_billing,
                wallet_email_attach_url=WALLET_EMAIL_ATTACH_PATH,
                saved_payment_method=saved_payment_method,
                api_base_url=ctx.api_base_url,
                identity_verification_checkout=purpose == "identity_verification",
                **verification_nudge,
            ),
            headers=_PRIVATE_CREDITS_HEADERS,
        )

    @app.get("/console/credits/stripe-details")
    async def console_credit_stripe_details(
        ctx: ConsoleDep,
        settings: SettingsDep,
    ) -> Response:
        """Hydrate Stripe-backed display data outside the page's TTFB.

        Both synchronous Stripe calls run concurrently in worker threads, so
        neither can block Uvicorn's event loop and hydration takes the slower
        call's latency rather than their sum. The selected workspace comes
        only from the authenticated console context; the client cannot request
        another tenant's Stripe metadata by supplying an id.
        """
        # The card and the payment history with its receipt links are for
        # owners and admins, as GET /v1/credits is.
        require_manager(ctx)
        credit = await run_in_threadpool(STORE.get_credit_account, ctx.workspace.id)
        payment_method_id = credit.stripe_payment_method_id if credit else None
        saved_payment_method, payment_result = await asyncio.gather(
            run_in_threadpool(
                _load_saved_payment_method,
                payment_method_id,
                settings,
            ),
            run_in_threadpool(
                _load_workspace_payments,
                ctx.workspace.id,
                settings,
            ),
        )
        payments, payments_available = payment_result

        def render_stripe_details() -> str:
            return render_template(
                "console/_credits_stripe_details.html",
                saved_payment_method=saved_payment_method,
                payments=payments,
                payments_available=payments_available,
                wallet_only_billing=is_wallet_only_user(ctx.user),
            )

        stripe_details_html = await run_in_threadpool(render_stripe_details)
        return HTMLResponse(
            stripe_details_html,
            headers=_PRIVATE_CREDITS_HEADERS,
        )

    @app.get("/console/credits/checkout")
    def console_credit_checkout_get(_ctx: ConsoleDep) -> Response:
        return RedirectResponse(url="/console/credits", status_code=302)

    @app.post("/console/credits/checkout")
    def console_credit_checkout(
        request: Request,
        ctx: ConsoleDep,
        settings: SettingsDep,
        amount: str = Form(...),
        payment_method: str = Form("auto"),
        purpose: str = Form(""),
        other_amount: str = Form(""),
    ) -> Response:
        # A completed card checkout saves the paying card as the workspace's
        # card (internal/webhook.py), so buying is a manager action too.
        require_manager(ctx)
        if amount == CHECKOUT_OTHER_AMOUNT:
            # The "Other" preset posts its dollar amount in a second field so
            # the preset radios and the free amount share one form name.
            amount = other_amount.strip()
        if is_wallet_only_user(ctx.user) and not is_stablecoin_checkout_method(
            payment_method
        ):
            return _wallet_only_redirect()
        origin = request_control_origin(request, settings)
        success_url, cancel_url = default_checkout_returns(
            origin, payment_method=payment_method, workspace_id=ctx.workspace.id
        )
        try:
            # CheckoutRequest validates payment_method against the Literal
            # set; the cast just tells mypy that the form value will be
            # checked at construction time.
            body = CheckoutRequest(
                amount=amount,
                workspace_id=ctx.workspace.id,
                payment_method=cast(Any, payment_method),
                purpose=cast(Any, purpose or None),
                success_url=success_url,
                cancel_url=cancel_url,
            )
        except ValidationError as exc:
            raise api_error(400, exc.errors()[0]["msg"], ErrorType.BAD_REQUEST) from exc
        credit = STORE.get_credit_account(ctx.workspace.id)
        try:
            data = (
                create_adyen_checkout_session(
                    body=body,
                    workspace_id=ctx.workspace.id,
                    customer_email=(
                        ctx.user.email if ctx.user.email and "@" in ctx.user.email else None
                    ),
                    settings=settings,
                )
                if body.payment_method == "adyen"
                else create_paypal_checkout_session(
                    body=body,
                    workspace_id=ctx.workspace.id,
                    initiating_user_id=ctx.user.id,
                    customer_email=ctx.user.email if ctx.user.email and "@" in ctx.user.email else None,
                    settings=settings,
                )
                if body.payment_method == "paypal"
                else create_checkout_session(
                    body=body,
                    workspace_id=ctx.workspace.id,
                    initiating_user_id=ctx.user.id,
                    customer_email=ctx.user.email if ctx.user.email and "@" in ctx.user.email else None,
                    customer_id=credit.stripe_customer_id if credit else None,
                    settings=settings,
                )
            )
        except HTTPException as exc:
            guard_code = checkout_guard_code(exc)
            if guard_code is not None:
                suffix = "&purpose=identity_verification" if (
                    guard_code == GUARD_CODE_AMOUNT_CAP and body.purpose == "identity_verification"
                ) else ""
                return RedirectResponse(url=f"/console/credits?error={guard_code}{suffix}", status_code=303)
            if exc.status_code == 400:
                raise
            return RedirectResponse(url="/console/credits?error=checkout_unavailable", status_code=303)
        if body.purpose == "identity_verification":
            data.update(
                money_pair(
                    "verification_topup_remaining",
                    identity_funding_remaining(
                        ctx.user,
                        ctx.workspace,
                        settings,
                        # Response metadata only; it does not approve checkout.
                        STORE.get_lifetime_topup_microdollars(
                            ctx.user.id,
                            allow_stale=True,
                        ),
                    ),
                )
            )
        if str(data.get("mode", "")).startswith("mock"):
            suffix = "&purpose=identity_verification" if body.purpose else ""
            return RedirectResponse(url=f"/console/credits?checkout=mock{suffix}", status_code=303)
        if data.get("mode") == "adyen":
            adyen_js_url, adyen_css_url = adyen_web_asset_urls(settings)
            checkout_config = {
                "clientKey": data["client_key"],
                "environment": data["environment"],
                "session": {"id": data["id"], "sessionData": data["session_data"]},
                "successUrl": success_url,
                "cancelUrl": cancel_url,
            }
            return HTMLResponse(
                render(
                    "console/adyen_checkout.html",
                    settings=settings,
                    ctx=ctx,
                    active="credits",
                    page_title="Adyen checkout",
                    page_subtitle="Add prepaid credits with Adyen.",
                    checkout_config=checkout_config,
                    adyen_js_url=adyen_js_url,
                    adyen_css_url=adyen_css_url,
                    adyen_js_sri=ADYEN_WEB_JS_SRI,
                    adyen_css_sri=ADYEN_WEB_CSS_SRI,
                    amount_display=money(int(data["amount_microdollars"])),
                    processing_fee_display=money(
                        int(data["processing_fee_microdollars"])
                    ),
                    total_display=money(int(data["total_microdollars"])),
                    api_base_url=ctx.api_base_url,
                )
            )
        return RedirectResponse(url=str(data["url"]), status_code=303)

    @app.get("/console/credits/paypal/capture")
    def console_paypal_capture(
        request: Request,
        ctx: ConsoleDep,
        settings: SettingsDep,
        token: str = "",
        workspace: str = "",
    ) -> Response:
        if is_wallet_only_user(ctx.user):
            return _wallet_only_redirect()
        if not token:
            return RedirectResponse(url="/console/credits?error=paypal_missing_order", status_code=303)
        # The order belongs to the workspace that started the checkout, whichever
        # one the console has selected. Starting a checkout needs the manager role,
        # so finishing one does too. Never try another workspace instead: a refused
        # attempt still counts against that workspace's daily PayPal limits.
        workspace_id = workspace or ctx.workspace.id
        if workspace_id not in ctx.manageable_workspace_ids:
            return RedirectResponse(url="/console/credits?error=paypal_other_workspace", status_code=303)
        try:
            result = capture_paypal_order_for_workspace(
                order_id=token,
                workspace_id=workspace_id,
                capture_user_id=ctx.user.id,
                settings=settings,
            )
        except HTTPException as exc:
            guard_code = checkout_guard_code(exc)
            if guard_code is not None:
                return RedirectResponse(url=f"/console/credits?error={guard_code}", status_code=303)
            return RedirectResponse(url="/console/credits?error=paypal_capture_failed", status_code=303)
        if result.status == "PENDING":
            return RedirectResponse(url="/console/credits?checkout=paypal_pending", status_code=303)
        if result.held:
            return RedirectResponse(
                url=f"/console/credits?error={CHECKOUT_GUARD_BILLING_PAUSED}", status_code=303
            )
        suffix = "paypal=credited" if result.credited else "paypal=duplicate"
        # The page names the case where another workspace is selected. It is not
        # selected here: the session is shared by every open tab, and a form in one
        # of them would then act on it.
        suffix += f"&credited_to={workspace_id}"
        return RedirectResponse(url=f"/console/credits?checkout=success&{suffix}", status_code=303)

    @app.post("/console/credits/payment-methods/add")
    def console_add_payment_method(
        request: Request,
        ctx: ConsoleDep,
        settings: SettingsDep,
    ) -> Response:
        require_manager(ctx)
        if is_wallet_only_user(ctx.user):
            return _wallet_only_redirect()
        credit = STORE.get_credit_account(ctx.workspace.id)
        origin = request_control_origin(request, settings)
        try:
            data = create_payment_method_session(
                workspace_id=ctx.workspace.id,
                customer_email=ctx.user.email if ctx.user.email and "@" in ctx.user.email else None,
                customer_id=credit.stripe_customer_id if credit else None,
                success_url=f"{origin}/console/credits?payment_method=success",
                cancel_url=f"{origin}/console/credits?payment_method=cancel",
                settings=settings,
            )
        except HTTPException as exc:
            guard_code = checkout_guard_code(exc)
            if guard_code is not None:
                return RedirectResponse(url=f"/console/credits?error={guard_code}", status_code=303)
            return RedirectResponse(url="/console/credits?error=payment_method_unavailable", status_code=303)
        if str(data.get("mode", "")).startswith("mock"):
            return RedirectResponse(url="/console/credits?payment_method=mock", status_code=303)
        return RedirectResponse(url=str(data["url"]), status_code=303)

    @app.post("/console/credits/payment-methods/manage")
    def console_manage_payment_methods(
        request: Request,
        ctx: ConsoleDep,
        settings: SettingsDep,
    ) -> Response:
        require_manager(ctx)
        if is_wallet_only_user(ctx.user):
            return _wallet_only_redirect()
        credit = STORE.get_credit_account(ctx.workspace.id)
        if not (credit and credit.stripe_customer_id):
            return RedirectResponse(url="/console/credits?error=no_payment_method", status_code=303)
        data = create_billing_portal_session(
            customer_id=credit.stripe_customer_id,
            return_url=f"{request_control_origin(request, settings)}/console/credits",
            settings=settings,
        )
        if data["mode"] == "mock":
            return RedirectResponse(url="/console/credits?payment_method=mock-portal", status_code=303)
        return RedirectResponse(url=data["url"], status_code=303)

    @app.post("/console/credits/payment-methods/remove")
    def console_remove_payment_method(
        ctx: ConsoleDep,
        settings: SettingsDep,
    ) -> Response:
        require_manager(ctx)
        try:
            result = remove_saved_payment_method(
                workspace_id=ctx.workspace.id,
                settings=settings,
            )
        except HTTPException:
            return RedirectResponse(url="/console/credits?error=payment_method_remove_failed", status_code=303)
        suffix = "removed" if result.get("removed") else "none"
        return RedirectResponse(url=f"/console/credits?payment_method={suffix}", status_code=303)

    @app.post("/console/credits/auto-refill")
    def console_save_auto_refill(
        ctx: ConsoleDep,
        settings: SettingsDep,
        background: BackgroundTasks,
        enabled: str = Form(""),
        threshold: int = Form(..., ge=10, le=500),
        amount: int = Form(..., ge=5, le=2000),
    ) -> Response:
        # Enabling charges the saved card off-session after every settle
        # below the threshold, so only owners and admins may change it.
        require_manager(ctx)
        credit = STORE.get_credit_account(ctx.workspace.id)
        # Reject the enable toggle if there's no saved payment method —
        # otherwise the trigger fires every settle and silently fails.
        truly_enable = enabled == "1"
        if truly_enable and is_wallet_only_user(ctx.user):
            return _wallet_only_redirect()
        if truly_enable and not (credit and credit.stripe_customer_id and credit.stripe_payment_method_id):
            return RedirectResponse(url="/console/credits?error=no_payment_method", status_code=303)
        threshold_microdollars = threshold * MICRODOLLARS_PER_DOLLAR
        amount_microdollars = amount * MICRODOLLARS_PER_DOLLAR
        try:
            # The store applies the same check; asking first keeps a refused
            # pair a form error rather than a server error.
            check_auto_refill_settings(
                enabled=truly_enable,
                threshold_microdollars=threshold_microdollars,
                amount_microdollars=amount_microdollars,
            )
            STORE.update_auto_refill_settings(
                ctx.workspace.id,
                enabled=truly_enable,
                threshold_microdollars=threshold_microdollars,
                amount_microdollars=amount_microdollars,
            )
            # This process's auto-refill checks read the new setting at
            # once; other processes read it within half a minute.
            from trusted_router.services.refill_followups import FOLLOW_UPS

            FOLLOW_UPS.setting_changed(ctx.workspace.id)
            if truly_enable:
                # Check the balance once now: a workspace already below its
                # threshold with nothing left to spend makes no settle to
                # trigger the check, as after a decline stop or a removed
                # card. A stop still in force refuses the charge.
                background.add_task(maybe_charge_after_settle, ctx.workspace.id, settings=settings)
        except AutoRefillSettingsError:
            return RedirectResponse(
                url="/console/credits?error=auto_refill_threshold", status_code=303
            )
        return RedirectResponse(url="/console/credits?saved=1", status_code=303)


def _saved_payment_method_fallback(
    payment_method_id: str | None,
) -> dict[str, Any] | None:
    if not payment_method_id:
        return None
    return {
        "id_tail": payment_method_id[-6:],
        "brand": None,
        "last4": None,
        "exp_month": None,
        "exp_year": None,
        "details_available": False,
    }


def _load_saved_payment_method(
    payment_method_id: str | None,
    settings: Settings,
) -> dict[str, Any] | None:
    try:
        return describe_saved_payment_method(
            payment_method_id=payment_method_id,
            settings=settings,
            raise_on_error=True,
        )
    except Exception:
        return _saved_payment_method_fallback(payment_method_id)


def _load_workspace_payments(
    workspace_id: str,
    settings: Settings,
) -> tuple[list[dict[str, Any]], bool]:
    try:
        return (
            list_workspace_payments(
                workspace_id=workspace_id,
                settings=settings,
                limit=20,
                raise_on_error=True,
            ),
            True,
        )
    except Exception:
        return [], False


def _wallet_only_redirect() -> RedirectResponse:
    return RedirectResponse(
        url="/console/credits?error=stablecoin_only",
        status_code=303,
    )
