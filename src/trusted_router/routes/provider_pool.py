"""Provider Pool screens: manage offers and inspect Pool statements/fills.

All routes and dependencies in this module are plain synchronous ``def``
functions because they call the blocking Store and the PostgreSQL exchange
driver (see ``tests/test_route_event_loop_isolation.py``).
"""

from __future__ import annotations

import csv
import hmac
import io
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any
from urllib.parse import quote, urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse

from trusted_router import pool_portal
from trusted_router.auth import SESSION_COOKIE_NAME
from trusted_router.catalog_aliases import model_display_name
from trusted_router.catalog_registry import MODELS, PROVIDERS
from trusted_router.config import Settings
from trusted_router.request_limits import enforce_authenticated_rate_limit
from trusted_router.routes.console.social_rewards import _same_origin
from trusted_router.storage import STORE
from trusted_router.storage_models import (
    AuthSession,
    ProviderAccessGrant,
    User,
    Workspace,
)
from trusted_router.token_auction import lifecycle, offerable, plain_grade, pricing
from trusted_router.token_auction.book import (
    ConflictError,
    NotFoundError,
    Offer,
    RuleError,
)
from trusted_router.token_auction.lifecycle import (
    OFFER_PAUSED_FOR_ERRORS,
    GrantStatus,
    OfferStatus,
)
from trusted_router.token_auction.views import SellerFill
from trusted_router.views import render_template

_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "same-origin",
    "X-Robots-Tag": "noindex, nofollow",
}
_UNAVAILABLE_HEADERS = {**_HEADERS, "Retry-After": "30"}

_FLASH: dict[str, tuple[str, str]] = {
    "saved:created": ("success", "Offer created. It is off until you turn it on."),
    "saved:turned_on": ("success", "Offer turned on."),
    "saved:paused": ("success", "Offer paused."),
    "saved:withdrawn": ("success", "Offer withdrawn."),
    "saved:limit": ("success", "Price changed."),
    "saved:capacity": ("success", "Capacity changed."),
    "error:choice": ("error", "Choose one of the models listed for this provider."),
    "error:limit": (
        "error",
        "That price was not understood. Give a percent such as 85, or a fixed price such as 0.36.",
    ),
    "error:capacity": (
        "error",
        "Requests to run at once must be a whole number from 0 to 1,000,000.",
    ),
    "error:workspace": ("error", "Choose an account you manage."),
    "error:workspace_not_allowed": ("error", "Pool is not open to this account yet."),
    "error:not_offerable": (
        "error",
        "This model can no longer be offered in this grade, so the offer cannot be turned on. Withdraw it.",
    ),
    "error:conflict": (
        "error",
        "This provider already has an offer for that model in that grade. Change the one listed below.",
    ),
    "error:grade_closed": ("error", "That grade is not open in Pool yet."),
    "error:offer_withdrawn": ("error", "This offer was withdrawn."),
    "error:offer_suspended": ("error", "This offer is suspended by the exchange."),
    "error:refused": ("error", "That change was refused."),
}

_GRANT_STATUS_LABELS: dict[GrantStatus, str] = {
    GrantStatus.OFFERED: "Waiting for the gateway",
    GrantStatus.CLAIMED: "Running",
    GrantStatus.SETTLED: "Settled",
    GrantStatus.LAPSED: "Handed back",
}

_FILLS_PAGE_SIZE = 50
_CSV_PAGE_SIZE = 200
_CSV_MAX_PAGES = 100
_CSV_HEADER = (
    "created_at",
    "settled_at",
    "updated_at",
    "grant_id",
    "clear_id",
    "grade",
    "model",
    "offer_id",
    "status",
    "requests_granted",
    "requests_delivered",
    "weighted_tokens",
    "price_microdollars_per_billion_weighted_tokens",
    "gross_microdollars",
    "fee_microdollars",
    "net_microdollars",
)


@dataclass(frozen=True, slots=True)
class _ProviderSwitchGrant:
    """One catalog-backed provider switcher link with a pre-encoded href."""

    provider: str
    href: str


def _provider_switcher_grants(
    grants: list[ProviderAccessGrant],
    *,
    suffix: str,
) -> list[_ProviderSwitchGrant]:
    return [
        _ProviderSwitchGrant(
            provider=grant.provider,
            href=f"/provider/{quote(grant.provider, safe='')}{suffix}",
        )
        for grant in grants
        if grant.provider in PROVIDERS
    ]


# The provider access role that may create, turn on, pause, reprice, resize and
# withdraw offers. Viewers (for example operations staff) see offers and
# statements only.
PROVIDER_POOL_CHANGE_ROLE = "admin"


@dataclass(frozen=True)
class ProviderPoolContext:
    """Authenticated provider-portal session scoped to one granted provider."""

    user: User
    session: AuthSession
    grants: list[ProviderAccessGrant]
    selected_grant: ProviderAccessGrant
    workspaces: tuple[Workspace, ...]
    management_workspace_ids: frozenset[str]

    @property
    def provider(self) -> str:
        return self.selected_grant.provider

    @property
    def can_change_offers(self) -> bool:
        """Only an admin grant changes offers; a viewer grant only reads them."""
        return self.selected_grant.role == PROVIDER_POOL_CHANGE_ROLE


def require_provider_pool_context(
    provider: str,
    request: Request,
) -> ProviderPoolContext:
    """Authenticate the session, enforce rate limits, and verify exact provider grant."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    auth_ctx = (
        STORE.session_auth_context(token, requested_workspace_id=None)
        if token
        else None
    )
    if (
        auth_ctx is None
        or auth_ctx.session.state != "active"
        or auth_ctx.user is None
    ):
        raise HTTPException(
            status_code=302,
            headers={"Location": "/?reason=signin&next=/provider"},
        )
    settings: Settings = request.app.state.settings
    enforce_authenticated_rate_limit(
        request,
        settings,
        credential_kind="session",
        stable_subject=auth_ctx.session.lookup_hash,
    )
    grants = STORE.list_provider_access_for_user(auth_ctx.user.id)
    selected_grant = next((grant for grant in grants if grant.provider == provider), None)
    if selected_grant is None or provider not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Not Found")
    catalog_grants = [grant for grant in grants if grant.provider in PROVIDERS]
    return ProviderPoolContext(
        user=auth_ctx.user,
        session=auth_ctx.session,
        grants=catalog_grants,
        selected_grant=selected_grant,
        workspaces=auth_ctx.workspaces,
        management_workspace_ids=auth_ctx.management_workspace_ids,
    )


def require_provider_pool_post_context(
    provider: str,
    request: Request,
) -> ProviderPoolContext:
    """Enforce same-origin, then authentication and the provider grant, then an
    admin grant, on every POST: each one changes an offer."""
    settings: Settings = request.app.state.settings
    _same_origin(request, settings)
    context = require_provider_pool_context(provider, request)
    if not context.can_change_offers:
        raise HTTPException(
            status_code=403,
            detail="Only an admin of this provider can change its Pool offers.",
        )
    return context


ProviderPoolDep = Annotated[
    ProviderPoolContext,
    Depends(require_provider_pool_context),
]
ProviderPoolPostDep = Annotated[
    ProviderPoolContext,
    Depends(require_provider_pool_post_context),
]


def _require_csrf(context: ProviderPoolContext, csrf_token: str) -> None:
    expected = pool_portal.pool_offers_csrf_token(
        context.session,
        context.user.id,
        context.provider,
    )
    if not csrf_token or not hmac.compare_digest(csrf_token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=403,
            detail="Invalid confirmation. Reload the page and try again.",
        )


def _offers_url(provider: str, *, saved: str | None = None, error: str | None = None) -> str:
    base = f"/provider/{quote(provider, safe='')}/offers"
    if saved:
        return f"{base}?{urlencode({'saved': saved})}"
    if error:
        return f"{base}?{urlencode({'error': error})}"
    return base


def _offers_redirect(
    provider: str,
    *,
    saved: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    return RedirectResponse(
        url=_offers_url(provider, saved=saved, error=error),
        status_code=303,
        headers=_HEADERS,
    )


def _refusal_error_key(
    exchange: pool_portal.PoolExchange,
    provider: str,
    offer_id: str,
) -> str:
    try:
        current = pool_portal.call_exchange(lambda: exchange.book.get_offer(offer_id))
    except (RuleError, NotFoundError):
        return "refused"
    if current is None or current.provider != provider:
        return "refused"
    if current.status is OfferStatus.WITHDRAWN:
        return "offer_withdrawn"
    if current.status is OfferStatus.SUSPENDED:
        return "offer_suspended"
    return "refused"


def _load_owned_offer(
    exchange: pool_portal.PoolExchange,
    context: ProviderPoolContext,
    offer_id: str,
) -> Offer:
    def _fetch() -> Offer | None:
        return exchange.book.get_offer(offer_id)

    try:
        offer = pool_portal.call_exchange(_fetch)
    except RuleError:
        raise HTTPException(status_code=404, detail="Not Found") from None
    if (
        offer is None or offer.provider != context.provider
        or offer.owner not in context.management_workspace_ids
    ):
        raise HTTPException(status_code=404, detail="Not Found")
    return offer


def _resolve_statement_workspace(
    context: ProviderPoolContext,
    exchange: pool_portal.PoolExchange,
    account: str | None,
) -> Workspace | None:
    workspace_by_id = {ws.id: ws for ws in context.workspaces}
    if account is not None:
        selected = workspace_by_id.get(account)
        if selected is None:
            raise HTTPException(status_code=404, detail="Not Found")
        return selected
    if not context.workspaces:
        return None
    offers = pool_portal.call_exchange(lambda: exchange.views.offers_for_provider(context.provider))
    offer_owners = {offer.owner for offer in offers}
    for ws in context.workspaces:
        if ws.id in offer_owners:
            return ws
    return context.workspaces[0]


def _offer_view(
    offer: Offer,
    *,
    settings: Settings,
    index_level: int | None,
    workspace_by_id: dict[str, Workspace],
    management_workspace_ids: frozenset[str],
) -> dict[str, Any]:
    model_info = MODELS.get(offer.model)
    display_name = model_display_name(model_info) if model_info is not None else offer.model
    grade_label = pool_portal.grade_title(offer.grade)
    index_grade_label = pool_portal.grade_title(plain_grade(offer.grade))
    owner_ws = workspace_by_id.get(offer.owner)
    paid_to = owner_ws.name if owner_ws is not None else "an account you are not a member of"

    if offer.limit_bps is not None:
        limit_primary = (
            f"{pool_portal.format_percent_bps(offer.limit_bps)} of the {index_grade_label} index"
        )
        if index_level is not None:
            resolved_price = pricing.price_at(index_level, offer.limit_bps)
            inp, out = pool_portal.format_price_rates(resolved_price)
            limit_secondary = f"Today: {inp} / 1M input · {out} / 1M output"
        else:
            limit_secondary = "The index is not available right now."
        limit_kind = "percent"
        limit_percent_input = pool_portal.format_percent_bps_input(offer.limit_bps)
        limit_price_input = ""
    else:
        assert offer.limit_price is not None
        inp, out = pool_portal.format_price_rates(offer.limit_price)
        limit_primary = f"{inp} / 1M input · {out} / 1M output"
        if index_level is not None:
            pct_bps = pricing.percent_of_index_bps(offer.limit_price, index_level)
            limit_secondary = f"Fixed price, {pool_portal.format_percent_bps(pct_bps)} of today's index"
        else:
            limit_secondary = "Fixed price"
        limit_kind = "price"
        limit_percent_input = ""
        limit_price_input = pool_portal.format_fixed_price_input(offer.limit_price)

    paused_for_errors = (
        offer.status is OfferStatus.PAUSED
        and offer.paused_for == OFFER_PAUSED_FOR_ERRORS
    )
    # The grades follow the index every day, so a live offer's model can leave
    # its grade. The book then leaves the offer out of matching (AuctionBook
    # offerable_now) but keeps it, and it sells again if the model returns.
    # The same test the book's matching applies (AuctionBook offerable_now), not
    # can_be_offered: whether the grade is switched on is a separate matter.
    not_selling = offer.status is OfferStatus.LIVE and not offerable.is_offerable(
        offer.grade, offer.provider, offer.model
    )
    # Why: the model left the grade, or it is still in the grade but this
    # provider's route for it no longer qualifies (expired, retired, or not
    # confidential enough for a plain grade).
    left_grade = not_selling and not offerable.in_grade(offer.grade, offer.model)
    can_turn_on = False
    turn_on_blocked_reason: str | None = None
    if offer.status is OfferStatus.PAUSED:
        if not pool_portal.can_be_offered(settings, offer.grade, offer.provider, offer.model):
            turn_on_blocked_reason = (
                "This model can no longer be offered in this grade, "
                "so the offer cannot be turned on. Withdraw it."
            )
        elif not pool_portal.selling_allowed(settings, offer.provider, offer.owner):
            turn_on_blocked_reason = "Pool is not open to this account yet."
        else:
            can_turn_on = True

    return {
        "offer_id": offer.offer_id,
        "offer_id_url": quote(offer.offer_id, safe=""),
        "grade": offer.grade,
        "grade_label": grade_label,
        "model": offer.model,
        "display_name": display_name,
        "status": offer.status.value,
        "paused_for_errors": paused_for_errors,
        "not_selling": not_selling,
        "left_grade": left_grade,
        "limit_primary": limit_primary,
        "limit_secondary": limit_secondary,
        "limit_kind": limit_kind,
        "limit_percent_input": limit_percent_input,
        "limit_price_input": limit_price_input,
        "max_concurrency": offer.max_concurrency,
        "in_flight": offer.in_flight,
        "free_capacity": lifecycle.free_capacity(offer.max_concurrency, offer.in_flight),
        "reveal_provider": offer.reveal_provider,
        "paid_to": paid_to,
        "manager": offer.owner in management_workspace_ids,
        "updated_at": pool_portal.format_utc_datetime(offer.updated_at),
        "updated_at_iso": pool_portal.format_iso_utc(offer.updated_at),
        "can_turn_on": can_turn_on,
        "turn_on_blocked_reason": turn_on_blocked_reason,
    }


def _csv_row_bytes(values: tuple[object, ...] | list[object]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(values)
    return buf.getvalue().encode("utf-8")


def _safe_filename_slug(value: str) -> str:
    return value.replace('"', "").replace("\r", "").replace("\n", "")


def _render_unavailable(
    settings: Settings,
    context: ProviderPoolContext,
    *,
    active: str,
    page_title: str,
    page_subtitle: str,
    console_next_path: str,
) -> HTMLResponse:
    provider_url = quote(context.provider, safe="")
    html = render_template(
        "console/_pool_unavailable.html",
        page_title=page_title,
        page_subtitle=page_subtitle,
        user=context.user,
        user_email=context.user.email,
        workspaces=[],
        current_workspace_id="",
        console_next_path=console_next_path,
        provider_mode=True,
        pool_enabled=True,
        active=active,
        grants=context.grants,
        selected_provider=context.provider,
        selected_provider_url=provider_url,
        selected_role=context.selected_grant.role,
        static_version=settings.release,
    )
    return HTMLResponse(html, status_code=503, headers=_UNAVAILABLE_HEADERS)


def register_provider_pool_routes(app: FastAPI) -> None:
    """Register the provider Pool offers, statement, and CSV routes."""
    settings: Settings = app.state.settings

    @app.get(
        "/provider/{provider}/offers",
        response_class=HTMLResponse,
        include_in_schema=False,
    )
    def provider_pool_offers(
        provider: str,
        context: ProviderPoolDep,
        saved: str | None = None,
        error: str | None = None,
    ) -> HTMLResponse:
        flash = None
        if saved:
            flash = _FLASH.get(f"saved:{saved}")
        elif error:
            flash = _FLASH.get(f"error:{error}")

        configured_grades = settings.auction_grade_list

        def _load_offers_and_indices() -> tuple[tuple[Offer, ...], dict[str, int | None]]:
            exchange = pool_portal.pool_exchange(settings)
            loaded_offers = exchange.views.offers_for_provider(context.provider)
            grades_to_read: list[str] = list(configured_grades)
            for grade in configured_grades:
                base = plain_grade(grade)
                if base not in grades_to_read:
                    grades_to_read.append(base)
            for offer in loaded_offers:
                if offer.grade not in grades_to_read:
                    grades_to_read.append(offer.grade)
            levels = {grade: exchange.index_level(grade) for grade in grades_to_read}
            return loaded_offers, levels

        try:
            raw_offers, index_levels = pool_portal.call_exchange(_load_offers_and_indices)
        except pool_portal.PoolUnavailableError:
            return _render_unavailable(
                settings,
                context,
                active="pool-offers",
                page_title=f"{context.provider} Pool offers",
                page_subtitle=(
                    "Offer spare capacity to Pool, "
                    "the auction that runs once a minute."
                ),
                console_next_path=f"/provider/{quote(context.provider, safe='')}/offers",
            )

        grade_rank = {grade: idx for idx, grade in enumerate(configured_grades)}
        ordered_offers = sorted(
            raw_offers,
            key=lambda offer: (
                0 if offer.grade in grade_rank else 1,
                grade_rank.get(offer.grade, 0),
                offer.grade,
                offer.model,
            ),
        )

        workspace_by_id = {ws.id: ws for ws in context.workspaces}
        offer_views = [
            _offer_view(
                offer,
                settings=settings,
                index_level=index_levels.get(offer.grade),
                workspace_by_id=workspace_by_id,
                management_workspace_ids=context.management_workspace_ids,
            )
            for offer in ordered_offers
        ]

        grade_references = []
        seen_index_grades: set[str] = set()
        for grade in configured_grades:
            base = plain_grade(grade)
            if base in seen_index_grades:
                continue
            seen_index_grades.add(base)
            level = index_levels.get(base)
            if level is None:
                level = index_levels.get(grade)
            if level is not None:
                p100 = pricing.price_at(level, pricing.BASIS_POINTS)
                inp, out = pool_portal.format_price_rates(p100)
                rate_text = f"{inp} / 1M input · {out} / 1M output"
            else:
                rate_text = None
            grade_references.append(
                {
                    "grade": base,
                    "label": pool_portal.grade_title(base),
                    "rate_text": rate_text,
                }
            )

        choices = pool_portal.offer_choices(context.provider, configured_grades)
        choice_views = [
            {
                "value": c.value,
                "grade": c.grade,
                "grade_label": pool_portal.grade_title(c.grade),
                "model": c.model,
                "display_name": c.display_name,
            }
            for c in choices
        ]
        qualifying_grades = (
            pool_portal.qualifying_models_by_grade(configured_grades)
            if not choices
            else ()
        )

        managed_workspaces = [
            ws for ws in context.workspaces if ws.id in context.management_workspace_ids
        ]
        allowed_managed_workspaces = [
            ws
            for ws in managed_workspaces
            if pool_portal.selling_allowed(settings, context.provider, ws.id)
        ]

        if not choices:
            create_state = "no_models"
        elif not context.can_change_offers:
            create_state = "viewer"
        elif not managed_workspaces:
            create_state = "no_managed_account"
        elif not allowed_managed_workspaces:
            create_state = "not_allowed"
        else:
            create_state = "ready"

        # A viewer gets no forms, so no token either.
        csrf_token = (
            pool_portal.pool_offers_csrf_token(
                context.session,
                context.user.id,
                context.provider,
            )
            if context.can_change_offers
            else ""
        )
        html = render_template(
            "provider/pool_offers.html",
            page_title=f"{context.provider} Pool offers",
            page_subtitle=(
                "Offer spare capacity to Pool, "
                "the auction that runs once a minute."
            ),
            user=context.user,
            user_email=context.user.email,
            workspaces=[],
            current_workspace_id="",
            console_next_path=f"/provider/{quote(context.provider, safe='')}/offers",
            provider_mode=True,
            pool_enabled=True,
            active="pool-offers",
            grants=_provider_switcher_grants(context.grants, suffix="/offers"),
            selected_provider=context.provider,
            selected_provider_url=quote(context.provider, safe=""),
            selected_role=context.selected_grant.role,
            static_version=settings.release,
            flash=flash,
            csrf_token=csrf_token,
            can_change_offers=context.can_change_offers,
            fee_percent=pool_portal.format_fee_percent(settings.auction_fee_bps),
            grade_references=grade_references,
            offers=offer_views,
            choices=choice_views,
            qualifying_grades=qualifying_grades,
            create_state=create_state,
            allowed_managed_workspaces=allowed_managed_workspaces,
        )
        return HTMLResponse(html, headers=_HEADERS)

    @app.post(
        "/provider/{provider}/offers",
        response_class=RedirectResponse,
        include_in_schema=False,
    )
    def provider_pool_create_offer(
        provider: str,
        context: ProviderPoolPostDep,
        csrf_token: str = Form(""),
        choice: str = Form(""),
        limit_kind: str = Form(""),
        limit_percent: str = Form(""),
        limit_price: str = Form(""),
        max_concurrency: str = Form(""),
        reveal_provider: str = Form(""),
        workspace_id: str = Form(""),
    ) -> Response:
        _require_csrf(context, csrf_token)
        choices = pool_portal.offer_choices(context.provider, settings.auction_grade_list)
        selected = next((item for item in choices if item.value == choice), None)
        if selected is None:
            return _offers_redirect(context.provider, error="choice")
        try:
            limit_price_val, limit_bps_val = pool_portal.parse_offer_limit(
                limit_kind,
                limit_percent,
                limit_price,
            )
        except pool_portal.PoolInputError:
            return _offers_redirect(context.provider, error="limit")
        try:
            capacity_val = pool_portal.parse_capacity(max_concurrency)
        except pool_portal.PoolInputError:
            return _offers_redirect(context.provider, error="capacity")
        if workspace_id not in context.management_workspace_ids:
            return _offers_redirect(context.provider, error="workspace")
        if not pool_portal.selling_allowed(settings, context.provider, workspace_id):
            return _offers_redirect(context.provider, error="workspace_not_allowed")

        offer_id = f"offer_{uuid.uuid4().hex}"
        try:
            pool_portal.call_exchange(
                lambda: pool_portal.pool_exchange(settings).book.place_offer(
                    offer_id=offer_id,
                    grade=selected.grade,
                    owner=workspace_id,
                    provider=selected.provider,
                    model=selected.model,
                    limit_price=limit_price_val,
                    limit_bps=limit_bps_val,
                    max_concurrency=capacity_val,
                    reveal_provider=(reveal_provider == "yes"),
                )
            )
        except ConflictError:
            return _offers_redirect(context.provider, error="conflict")
        except NotFoundError:
            return _offers_redirect(context.provider, error="grade_closed")
        except RuleError:
            return _offers_redirect(context.provider, error="refused")
        return _offers_redirect(context.provider, saved="created")

    # Offer ids are opaque text, but a URL path cannot carry ".", "..", or ids
    # with line feeds or other control characters; those action links do not open.
    # No code creates such ids (this page generates every offer id as offer_<hex>).
    @app.post(
        "/provider/{provider}/offers/{offer_id:path}/turn-on",
        response_class=RedirectResponse,
        include_in_schema=False,
    )
    def provider_pool_turn_on_offer(
        provider: str,
        offer_id: str,
        context: ProviderPoolPostDep,
        csrf_token: str = Form(""),
    ) -> Response:
        _require_csrf(context, csrf_token)
        exchange = pool_portal.call_exchange(lambda: pool_portal.pool_exchange(settings))
        offer = _load_owned_offer(exchange, context, offer_id)
        if offer.status is OfferStatus.WITHDRAWN:
            return _offers_redirect(context.provider, error="offer_withdrawn")
        if offer.status is OfferStatus.SUSPENDED:
            return _offers_redirect(context.provider, error="offer_suspended")
        if not pool_portal.can_be_offered(settings, offer.grade, offer.provider, offer.model):
            return _offers_redirect(context.provider, error="not_offerable")
        if not pool_portal.selling_allowed(settings, offer.provider, offer.owner):
            return _offers_redirect(context.provider, error="workspace_not_allowed")
        try:
            pool_portal.call_exchange(lambda: exchange.book.resume_offer(offer.offer_id))
        except NotFoundError:
            raise HTTPException(status_code=404, detail="Not Found") from None
        except RuleError:
            return _offers_redirect(
                context.provider,
                error=_refusal_error_key(exchange, context.provider, offer.offer_id),
            )
        return _offers_redirect(context.provider, saved="turned_on")

    @app.post(
        "/provider/{provider}/offers/{offer_id:path}/pause",
        response_class=RedirectResponse,
        include_in_schema=False,
    )
    def provider_pool_pause_offer(
        provider: str,
        offer_id: str,
        context: ProviderPoolPostDep,
        csrf_token: str = Form(""),
    ) -> Response:
        _require_csrf(context, csrf_token)
        exchange = pool_portal.call_exchange(lambda: pool_portal.pool_exchange(settings))
        offer = _load_owned_offer(exchange, context, offer_id)
        try:
            pool_portal.call_exchange(lambda: exchange.book.pause_offer(offer.offer_id))
        except NotFoundError:
            raise HTTPException(status_code=404, detail="Not Found") from None
        except RuleError:
            return _offers_redirect(
                context.provider,
                error=_refusal_error_key(exchange, context.provider, offer.offer_id),
            )
        return _offers_redirect(context.provider, saved="paused")

    @app.post(
        "/provider/{provider}/offers/{offer_id:path}/withdraw",
        response_class=RedirectResponse,
        include_in_schema=False,
    )
    def provider_pool_withdraw_offer(
        provider: str,
        offer_id: str,
        context: ProviderPoolPostDep,
        csrf_token: str = Form(""),
    ) -> Response:
        _require_csrf(context, csrf_token)
        exchange = pool_portal.call_exchange(lambda: pool_portal.pool_exchange(settings))
        offer = _load_owned_offer(exchange, context, offer_id)
        try:
            pool_portal.call_exchange(lambda: exchange.book.withdraw_offer(offer.offer_id))
        except NotFoundError:
            raise HTTPException(status_code=404, detail="Not Found") from None
        except RuleError:
            return _offers_redirect(
                context.provider,
                error=_refusal_error_key(exchange, context.provider, offer.offer_id),
            )
        return _offers_redirect(context.provider, saved="withdrawn")

    @app.post(
        "/provider/{provider}/offers/{offer_id:path}/limit",
        response_class=RedirectResponse,
        include_in_schema=False,
    )
    def provider_pool_change_offer_limit(
        provider: str,
        offer_id: str,
        context: ProviderPoolPostDep,
        csrf_token: str = Form(""),
        limit_kind: str = Form(""),
        limit_percent: str = Form(""),
        limit_price: str = Form(""),
    ) -> Response:
        _require_csrf(context, csrf_token)
        exchange = pool_portal.call_exchange(lambda: pool_portal.pool_exchange(settings))
        offer = _load_owned_offer(exchange, context, offer_id)
        try:
            limit_price_val, limit_bps_val = pool_portal.parse_offer_limit(
                limit_kind,
                limit_percent,
                limit_price,
            )
        except pool_portal.PoolInputError:
            return _offers_redirect(context.provider, error="limit")
        try:
            pool_portal.call_exchange(
                lambda: exchange.book.change_offer_limit(
                    offer.offer_id,
                    limit_price=limit_price_val,
                    limit_bps=limit_bps_val,
                )
            )
        except NotFoundError:
            raise HTTPException(status_code=404, detail="Not Found") from None
        except RuleError:
            return _offers_redirect(
                context.provider,
                error=_refusal_error_key(exchange, context.provider, offer.offer_id),
            )
        return _offers_redirect(context.provider, saved="limit")

    @app.post(
        "/provider/{provider}/offers/{offer_id:path}/capacity",
        response_class=RedirectResponse,
        include_in_schema=False,
    )
    def provider_pool_change_offer_capacity(
        provider: str,
        offer_id: str,
        context: ProviderPoolPostDep,
        csrf_token: str = Form(""),
        max_concurrency: str = Form(""),
    ) -> Response:
        _require_csrf(context, csrf_token)
        exchange = pool_portal.call_exchange(lambda: pool_portal.pool_exchange(settings))
        offer = _load_owned_offer(exchange, context, offer_id)
        try:
            capacity_val = pool_portal.parse_capacity(max_concurrency)
        except pool_portal.PoolInputError:
            return _offers_redirect(context.provider, error="capacity")
        try:
            pool_portal.call_exchange(
                lambda: exchange.book.change_offer_capacity(
                    offer.offer_id,
                    capacity_val,
                )
            )
        except NotFoundError:
            raise HTTPException(status_code=404, detail="Not Found") from None
        except RuleError:
            return _offers_redirect(
                context.provider,
                error=_refusal_error_key(exchange, context.provider, offer.offer_id),
            )
        return _offers_redirect(context.provider, saved="capacity")

    @app.get(
        "/provider/{provider}/pool",
        response_class=HTMLResponse,
        include_in_schema=False,
    )
    def provider_pool_statement_page(
        provider: str,
        context: ProviderPoolDep,
        account: str | None = Query(default=None),
        days: int = Query(default=30, ge=1, le=92),
        before_at: str | None = Query(default=None),
        before_id: str | None = Query(default=None),
    ) -> HTMLResponse:
        try:
            cursor = pool_portal.parse_cursor(before_at, before_id)
        except pool_portal.PoolInputError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        today = pool_portal.utc_today()
        try:
            exchange = pool_portal.call_exchange(lambda: pool_portal.pool_exchange(settings))
            selected_workspace = _resolve_statement_workspace(context, exchange, account)

            if selected_workspace is not None:
                seller_id = selected_workspace.id
                daily_rows = pool_portal.call_exchange(
                    lambda: exchange.views.provider_daily(
                        seller_id,
                        context.provider,
                        days=days,
                        today=today,
                    )
                )
                fill_rows = pool_portal.call_exchange(
                    lambda: exchange.views.provider_fills(
                        seller_id,
                        context.provider,
                        limit=_FILLS_PAGE_SIZE,
                        before=cursor,
                        days=days,
                        today=today,
                    )
                )
            else:
                daily_rows = ()
                fill_rows = ()
        except pool_portal.PoolUnavailableError:
            return _render_unavailable(
                settings,
                context,
                active="pool-statement",
                page_title=f"{context.provider} Pool statement",
                page_subtitle=(
                    "What Pool paid this account for this provider's fills. Buyers are never named."
                ),
                console_next_path=f"/provider/{quote(context.provider, safe='')}/pool",
            )

        totals = {
            "fills": pool_portal.format_count(sum(day.fills for day in daily_rows)),
            "delivered_requests": pool_portal.format_count(
                sum(day.delivered_requests for day in daily_rows)
            ),
            "weighted_tokens": pool_portal.format_count(
                sum(day.weighted_tokens for day in daily_rows)
            ),
            "gross": pool_portal.format_money(sum(day.charged_microdollars for day in daily_rows)),
            "fee": pool_portal.format_money(sum(day.fee_microdollars for day in daily_rows)),
            "net": pool_portal.format_money(sum(day.earned_microdollars for day in daily_rows)),
        }

        daily_views = [
            {
                "day": day.day.isoformat(),
                "fills": pool_portal.format_count(day.fills),
                "delivered_requests": pool_portal.format_count(day.delivered_requests),
                "weighted_tokens": pool_portal.format_count(day.weighted_tokens),
                "gross": pool_portal.format_money(day.charged_microdollars),
                "fee": pool_portal.format_money(day.fee_microdollars),
                "net": pool_portal.format_money(day.earned_microdollars),
            }
            for day in daily_rows
        ]

        fill_views = []
        for fill in fill_rows:
            inp, out = pool_portal.format_price_rates(fill.price)
            fill_views.append(
                {
                    "grant_id": fill.grant_id,
                    "settled_at": pool_portal.format_utc_datetime(fill.updated_at),
                    "settled_at_iso": pool_portal.format_iso_utc(fill.updated_at),
                    "grade_label": pool_portal.grade_title(fill.grade),
                    "model": fill.model,
                    "quantity": pool_portal.format_count(fill.quantity),
                    "delivered_quantity": pool_portal.format_count(fill.delivered_quantity),
                    "weighted_tokens": pool_portal.format_count(fill.weighted_tokens),
                    "price_display": f"{inp} / 1M in · {out} / 1M out",
                    "gross": pool_portal.format_money(fill.charged_microdollars),
                    "fee": pool_portal.format_money(fill.fee_microdollars),
                    "net": pool_portal.format_money(fill.earned_microdollars),
                    "status": fill.status.value,
                    "status_label": _GRANT_STATUS_LABELS.get(fill.status, fill.status.value),
                }
            )

        provider_url = quote(context.provider, safe="")
        older_href: str | None = None
        newest_href: str | None = None
        csv_href: str | None = None
        if selected_workspace is not None:
            base_params = {"account": selected_workspace.id, "days": str(days)}
            csv_href = f"/provider/{provider_url}/pool.csv?{urlencode(base_params)}"
            if cursor is not None:
                newest_href = f"/provider/{provider_url}/pool?{urlencode(base_params)}"
            if len(fill_rows) == _FILLS_PAGE_SIZE:
                last_fill = fill_rows[-1]
                older_params = {
                    **base_params,
                    "before_at": pool_portal.format_iso_utc(last_fill.created_at),
                    "before_id": last_fill.grant_id,
                }
                older_href = f"/provider/{provider_url}/pool?{urlencode(older_params)}"

        day_options = sorted({7, 30, 90, days})

        html = render_template(
            "provider/pool_statement.html",
            page_title=f"{context.provider} Pool statement",
            page_subtitle="What Pool paid this account for this provider's fills. Buyers are never named.",
            user=context.user,
            user_email=context.user.email,
            workspaces=[],
            current_workspace_id="",
            console_next_path=f"/provider/{provider_url}/pool",
            provider_mode=True,
            pool_enabled=True,
            active="pool-statement",
            grants=_provider_switcher_grants(
                context.grants,
                suffix=f"/pool?{urlencode({'days': str(days)})}",
            ),
            selected_provider=context.provider,
            selected_provider_url=provider_url,
            selected_role=context.selected_grant.role,
            static_version=settings.release,
            fee_percent=pool_portal.format_fee_percent(settings.auction_fee_bps),
            accounts=context.workspaces,
            selected_account=selected_workspace,
            days=days,
            day_options=day_options,
            totals=totals,
            daily_rows=daily_views,
            fills=fill_views,
            older_href=older_href,
            newest_href=newest_href,
            csv_href=csv_href,
        )
        return HTMLResponse(html, headers=_HEADERS)

    @app.get(
        "/provider/{provider}/pool.csv",
        response_class=StreamingResponse,
        include_in_schema=False,
    )
    def provider_pool_csv(
        provider: str,
        context: ProviderPoolDep,
        account: str | None = Query(default=None),
        days: int = Query(default=30, ge=1, le=92),
    ) -> StreamingResponse:
        today = pool_portal.utc_today()
        exchange = pool_portal.call_exchange(lambda: pool_portal.pool_exchange(settings))
        selected_workspace = _resolve_statement_workspace(context, exchange, account)

        fills: list[SellerFill] = []
        if selected_workspace is not None:
            seller_id = selected_workspace.id

            def _fetch_fills(
                limit: int,
                before: tuple[datetime, str] | None,
            ) -> tuple[SellerFill, ...]:
                return pool_portal.call_exchange(
                    lambda: exchange.views.provider_fills(
                        seller_id,
                        context.provider,
                        limit=limit,
                        before=before,
                        days=days,
                        today=today,
                    )
                )

            cursor: tuple[datetime, str] | None = None
            reached_end = False
            for _ in range(_CSV_MAX_PAGES):
                page = _fetch_fills(_CSV_PAGE_SIZE, cursor)
                fills.extend(page)
                if len(page) < _CSV_PAGE_SIZE:
                    reached_end = True
                    break
                last = page[-1]
                cursor = (last.created_at, last.grant_id)

            if not reached_end:
                probe = _fetch_fills(1, cursor)
                if probe:
                    raise HTTPException(
                        status_code=400,
                        detail="Too many fills for one download. Choose a shorter period.",
                    )

        def _stream() -> Iterator[bytes]:
            yield _csv_row_bytes(_CSV_HEADER)
            for fill in fills:
                settled_iso = pool_portal.format_iso_utc(fill.updated_at)
                yield _csv_row_bytes(
                    (
                        pool_portal.format_iso_utc(fill.created_at),
                        settled_iso,
                        settled_iso,
                        fill.grant_id,
                        fill.clear_id,
                        fill.grade,
                        fill.model,
                        fill.offer_id,
                        fill.status.value,
                        fill.quantity,
                        fill.delivered_quantity,
                        fill.weighted_tokens,
                        fill.price,
                        fill.charged_microdollars,
                        fill.fee_microdollars,
                        fill.earned_microdollars,
                    )
                )

        safe_provider = _safe_filename_slug(context.provider)
        filename = f"trustedrouter-{safe_provider}-pool-{days}d.csv"
        return StreamingResponse(
            _stream(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "same-origin",
                "X-Content-Type-Options": "nosniff",
                "X-Robots-Tag": "noindex, nofollow",
            },
        )
