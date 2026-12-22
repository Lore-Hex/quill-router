"""Operator-only first listing. No session, grant, order, settlement or schedule changes."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from uuid import UUID

from trusted_router import pool_portal
from trusted_router.config import Settings
from trusted_router.storage import create_store
from trusted_router.store_protocol import Store
from trusted_router.token_auction.book import Offer
from trusted_router.token_auction.lifecycle import OfferStatus
from trusted_router.token_auction.portal_views import PortalViews
from trusted_router.token_auction.service import AuctionService, build_auction_service

logger = logging.getLogger("trusted_router.token_auction.offer_cli")


class Refused(Exception):
    """Only fixed messages from this command are safe to print."""


@dataclass(frozen=True)
class Listing:
    provider: str
    model: str
    grade: str
    admin: str
    workspace: str
    limit_price: int
    capacity: int
    offer_id: str

    def confirmation(self, book_id: str) -> str:
        payload = json.dumps([book_id, asdict(self)], sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()[:24]

    def check_live(self, offer: Offer | None) -> None:
        if not (
            offer
            and offer.offer_id == self.offer_id
            and offer.status is OfferStatus.LIVE
            and offer.owner == self.workspace
            and offer.provider == self.provider
            and offer.model == self.model
            and offer.grade == self.grade
            and offer.max_concurrency == self.capacity
            and not offer.reveal_provider
            and offer.limit_price == self.limit_price
            and offer.limit_bps is None
        ):
            raise Refused("offer absent, changed or not live; never automatically resume")


def authorize(settings: Settings, store: Store, spec: Listing) -> None:
    if not settings.auction_enabled or not pool_portal.selling_allowed(
        settings, spec.provider, spec.workspace
    ):
        raise Refused("Pool selling not enabled for this provider and workspace")
    if not pool_portal.can_be_offered(settings, spec.grade, spec.provider, spec.model):
        raise Refused("model not offerable for this provider and grade")
    if spec.capacity < 1:
        raise Refused("positive capacity required")
    user = store.get_user(spec.admin)
    if not user or user.id != spec.admin or user.disabled or not user.email_verified:
        raise Refused("verified active admin required")
    workspace = store.get_workspace(spec.workspace)
    if not (
        workspace
        and workspace.id == spec.workspace
        and workspace.owner_user_id == user.id
        and not workspace.deleted
        and not workspace.billing_paused
        and not workspace.federated_home
    ):
        raise Refused("active local workspace owned by admin required")
    if not any(
        grant.user_id == user.id and grant.provider == spec.provider and grant.role == "admin"
        for grant in store.list_provider_access_for_user(user.id)
    ):
        raise Refused("missing provider admin grant")


def run(
    settings: Settings,
    store: Store,
    service: AuctionService,
    spec: Listing,
    *,
    apply: str | None = None,
    inspect: bool = False,
) -> dict[str, object]:
    if inspect and apply is not None:
        raise Refused("inspection cannot activate an offer")
    authorize(settings, store, spec)
    book = service.book
    views = PortalViews(service.book_pool)
    grade = book.get_grade(spec.grade)
    if grade is None or grade.halted or service.fence.paused():
        raise Refused("grade or rounds unavailable")
    service.fence.require_verified()
    if inspect:
        offers = views.offers_for_provider(spec.provider, limit=500)
        if len(offers) == 500:
            raise Refused("incomplete provider inventory")
        # A portal listing has its own random ID. Never adopt it for a write.
        target = next(
            (o for o in offers if (o.model, o.grade) == (spec.model, spec.grade)), None
        )
        if target is None:
            return {
                "status": "absent",
                "provider_holds": sum(o.status is not OfferStatus.LIVE for o in offers),
            }
        if target.owner != spec.workspace:
            return {"status": "conflict", "workspace_matches": False}
        spec = replace(spec, offer_id=target.offer_id)
        try:
            spec.check_live(target)
        except Refused:
            return {
                "status": "conflict",
                "workspace_matches": True,
                "actual_status": target.status.value,
                "paused_for": target.paused_for,
                "capacity": target.max_concurrency,
                "reveal_provider": target.reveal_provider,
                "input_usd_per_million": (
                    pool_portal.format_fixed_price_input(target.limit_price)
                    if target.limit_price is not None else None
                ),
                "limit_bps": target.limit_bps,
            }
    confirmation = spec.confirmation(book.book_id())
    if apply is not None and apply != confirmation:
        raise Refused("confirmation mismatch; preview again")
    result: dict[str, object] = {
        "offer_id": spec.offer_id,
        "provider": spec.provider,
        "model": spec.model,
        "grade": spec.grade,
        "workspace_suffix": spec.workspace[-6:],
        "capacity": spec.capacity,
        "reveal_provider": False,
        "input_usd_per_million": pool_portal.format_fixed_price_input(spec.limit_price),
    }
    existing = book.get_offer(spec.offer_id)
    if existing is None and not inspect:
        offers = views.offers_for_provider(spec.provider, limit=500)
        if len(offers) == 500 or any(
            o.status is not OfferStatus.LIVE or (o.model, o.grade) == (spec.model, spec.grade)
            for o in offers
        ):
            raise Refused("review existing provider offers and holds")
        if apply is None:
            return {**result, "status": "preview", "confirmation": confirmation}
        # Re-read authority after the preview. Never call resume on a pre-existing ID.
        authorize(settings, store, spec)
        book.place_offer(
            offer_id=spec.offer_id,
            owner=spec.workspace,
            provider=spec.provider,
            grade=spec.grade,
            model=spec.model,
            max_concurrency=spec.capacity,
            limit_price=spec.limit_price,
            reveal_provider=False,
            activate_on_create=True,
        )
    spec.check_live(book.get_offer(spec.offer_id))
    fills = views.provider_fills(
        spec.workspace, spec.provider, days=1, today=pool_portal.utc_today()
    )
    return {
        **result,
        "status": "live",
        "created": existing is None,
        "recent_settled": [
            {
                "utc": f.created_at.isoformat(),
                "input_usd_per_million": pool_portal.format_fixed_price_input(f.price),
            }
            for f in fills
            if f.offer_id == spec.offer_id and f.delivered_quantity > 0
        ][:10],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for key in ("provider", "model", "grade", "admin", "workspace"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--request-id", type=UUID, required=True)
    parser.add_argument("--input-usd-per-million", required=True)
    parser.add_argument("--capacity", required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", metavar="PREVIEW_CONFIRMATION")
    action.add_argument("--inspect", action="store_true", help="read by provider/model/grade only")
    args = parser.parse_args()
    try:
        spec = Listing(
            args.provider,
            args.model,
            args.grade,
            args.admin,
            args.workspace,
            pool_portal.parse_limit_price(args.input_usd_per_million),
            pool_portal.parse_capacity(args.capacity),
            "offer_" + args.request_id.hex,
        )
        settings = Settings()
        store = create_store(settings, initialize_schema=False)
        with closing(build_auction_service(settings, store=store)) as service:
            receipt = run(settings, store, service, spec, apply=args.apply, inspect=args.inspect)
        print(json.dumps(receipt, sort_keys=True))
        return 0
    except (Refused, pool_portal.PoolInputError) as exc:
        logger.warning("auction_offer.refused reason=%s", exc)
    except Exception as exc:
        logger.error("auction_offer.unconfirmed error_type=%s; inspect the same ID before retrying",
                     type(exc).__name__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
